import re
from typing import Generator
from usbackup.libraries.cmd_exec import CmdExec
from usbackup.models.path import PathModel

__all__ = ['Checksums', 'ChecksumsError']

class ChecksumsError(Exception):
    pass

class Checksums:
    """
    SHA-256 checksums of files in the format of sha256sum, so a list can also be checked by hand with sha256sum -c.
    """
    # a leading backslash marks a name with escaped characters
    _line: re.Pattern = re.compile(r'(\\?)([0-9a-f]{64})  (.+)')
    # the files read by one call, so the names and the output stay small on a large folder
    batch_size: int = 10000
    # exit code of xargs when sha256sum could not read some of the files
    _unreadable_code: int = 123

    @classmethod
    async def compute(cls, folder: PathModel, names: list[str]) -> list[bytes | None]:
        """
        The checksums of the files names, relative to folder, in their order, computed on the host of folder. None for a file that can't be read.
        """
        digests = []

        for start in range(0, len(names), cls.batch_size):
            batch = names[start:start + cls.batch_size]
            # the names go through stdin, so a list of any length fits, NUL separated as a name can hold any other character
            output = await CmdExec.exec(['sh', '-c', 'cd "$1" && exec xargs -0 sha256sum --', 'sh', folder.path], host=folder.host, reuse_ssh=True, input='\0'.join(batch), strip=False, ok_codes=(cls._unreadable_code,))
            # sha256sum prints the checksums in the order of the names it was given, and skips the files it can't read
            checksums = cls.parse(output)
            checksum = next(checksums, None)

            for name in batch:
                if checksum and checksum[0] == name:
                    digests.append(checksum[1])
                    checksum = next(checksums, None)
                else:
                    digests.append(None)

            if checksum:
                raise ChecksumsError(f'Got the checksum of "{checksum[0]}", which was not asked for')

        return digests

    @classmethod
    def parse(cls, text: str) -> Generator[tuple[str, bytes], None, None]:
        """
        The file names and checksums of a list in the format of sha256sum, one line at a time.
        """
        # a newline in a name is escaped, any other character is kept as it is
        for line in re.finditer(r'[^\n]+', text):
            match = cls._line.fullmatch(line[0])

            if not match:
                raise ChecksumsError(f'Invalid checksum line "{line[0][:100]}"')

            escaped, digest, name = match.groups()
            yield re.sub(r'\\(.)', lambda char: {'n': '\n', 'r': '\r'}.get(char[1], char[1]), name) if escaped else name, bytes.fromhex(digest)

    @classmethod
    def line(cls, name: str, digest: bytes) -> str:
        """
        The line of a file in a list in the format of sha256sum.
        """
        # escaped like sha256sum does, only backslashes and newlines, which every version of it reads back
        if '\\' in name or '\n' in name:
            return f'\\{digest.hex()}  ' + name.replace('\\', '\\\\').replace('\n', '\\n') + '\n'

        return f'{digest.hex()}  {name}\n'
