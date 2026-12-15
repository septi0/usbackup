import os
import re
import ssl
import stat
import asyncio
from typing import NamedTuple
from usbackup.libraries.cmd_exec import CmdExec, CmdExecProcessError
from usbackup.models.path import PathModel

__all__ = ['Fs', 'FsError', 'Entry']

class FsError(Exception):
    pass

class Entry(NamedTuple):
    name: str
    # f file, d folder, l symlink, anything else as find's %y gives it
    type: str
    size: int

class Fs:
    # exit code ssh returns when the connection itself fails
    _ssh_connection_error: int = 255
    # sshpass reports a wrong password (5) and an unknown host key (6) itself, instead of ssh's 255
    _sshpass_login_errors: tuple[int, ...] = (5, 6)
    # exit code used by create_exclusive when the file already exists
    _exists_error: int = 17
    
    @classmethod
    async def mkdir(cls, path: PathModel, mode: str | None = None) -> None:
        """
        Create a directory at the specified path. The mode applies to the last directory only, when it is created.
        """
        if path.protocol == 'sftp':
            # sftp creates one level only and fails if it exists (the leading - ignores that), the mode is then set either way
            await cls._sftp(path, '\n'.join([f'-mkdir {cls._sftp_quote(path.path)}', *([f'chmod {mode} {cls._sftp_quote(path.path)}'] if mode else [])]))
            
            # sftp doesn't report failed commands, so the result is checked: a folder with that mode
            expected = stat.filemode(stat.S_IFDIR | int(mode or '0', 8))
            listing = (await cls._sftp(path, f'ls -l {cls._sftp_quote(os.path.dirname(path.path.rstrip("/")) or "/")}')).splitlines()
            
            if not any(line.endswith(f' {path.path.rstrip("/")}') and (not mode or line.startswith(expected)) for line in listing):
                raise FsError(f'Could not create "{path}"' + (f' with mode {mode}' if mode else ''))
            
            return

        await cls._exec(path, ["mkdir", "-p", *(["-m", mode] if mode else []), path.path])
    
    @classmethod
    async def ls(cls, path: PathModel) -> list[str]:
        """
        List the contents of a directory at the specified path.
        """
        try:
            if path.protocol == 'sftp':
                return [os.path.basename(entry) for entry in (await cls._sftp(path, f'ls -1 {cls._sftp_quote(path.path)}')).splitlines()]
            
            list = await cls._exec(path, ["ls", path.path])
        except CmdExecProcessError as e:
            cls._raise_connection_error(path, e)
            list = ''
        
        return list.splitlines()

    @classmethod
    async def entries(cls, path: PathModel) -> list[Entry]:
        """
        What the folder at path directly contains, or the file at path itself. Empty if path doesn't exist.
        """
        try:
            # null separated, a name can hold any other character
            output = await cls._exec(path, ['find', path.path, '-maxdepth', '1', '-printf', r'%d %y %s %f\0'])
        except CmdExecProcessError as e:
            cls._raise_connection_error(path, e)
            return []

        found = [line.split(' ', 3) for line in output.split('\0') if line]
        # depth 0 is path itself, listed only when it's not a folder
        entries = [Entry(name, kind, int(size)) for depth, kind, size, name in found if depth == '1' or kind != 'd']

        return sorted(entries)

    @classmethod
    async def files(cls, path: PathModel) -> dict[str, int]:
        """
        The regular files below the folder at path, by their path relative to it, with their inode (shared by hard links).
        """
        output = await cls._exec(path, ['find', path.path, '-type', 'f', '-printf', r'%i %P\0'])

        return {entry[2]: int(entry[1]) for entry in re.finditer(r'(\d+) ([^\0]+)\0', output)}

    @classmethod
    async def rm(cls, path: PathModel) -> None:
        """
        Remove a directory at the specified path.
        """
        await cls._exec(path, ["rm", "-rf", path.path])
        
    @classmethod
    async def mv(cls, src: PathModel, dst: PathModel) -> None:
        """
        Rename a file or directory. Fails instead of moving src inside dst if dst is an existing directory.
        """
        if src.host != dst.host:
            raise FsError("Source and destination must be on the same host")
        
        await cls._exec(src, ["mv", "-T", src.path, dst.path])
        
    @classmethod
    async def remove_atomically(cls, path: PathModel, staging: PathModel) -> None:
        """
        Remove a directory by renaming it to staging first, so an interrupted removal never leaves a partial directory at path.
        """
        if await cls.exists(path, 'd'):
            await cls.mv(path, staging)
        
        await cls.rm(staging)
    
    @classmethod
    async def read_text(cls, path: PathModel, *, strip: bool = True) -> str | None:
        """
        Return the content of the file at the specified path, or None if it cannot be read. strip removes the whitespace around it.
        """
        try:
            return await cls._exec(path, ["cat", path.path], strip=strip)
        except CmdExecProcessError as e:
            cls._raise_connection_error(path, e)
            return None
    
    @classmethod
    async def remove_if_content(cls, path: PathModel, content: str) -> None:
        """
        Remove the file at the specified path only if it holds exactly content.
        """
        await cls._exec(path, ["sh", "-c", 'if [ "$(cat "$1" 2>/dev/null)" = "$2" ]; then rm -f "$1"; fi', "sh", path.path, content])
    
    @classmethod
    async def create_exclusive(cls, path: PathModel, content: str = '') -> bool:
        """
        Atomically create a file holding content at the specified path. Returns False if the file already exists.
        """
        # the content is written to a temporary file and hard linked into place, so the file never exists partially written
        script = f'printf "%s" "$2" > "$1.$$" || exit 1; ln "$1.$$" "$1" 2>/dev/null; linked=$?; rm -f "$1.$$"; if [ $linked -eq 0 ]; then exit 0; elif [ -e "$1" ]; then exit {cls._exists_error}; else echo "cannot create $1" >&2; exit 1; fi'
        
        try:
            await cls._exec(path, ["sh", "-c", script, "sh", path.path, content])
        except CmdExecProcessError as e:
            if e.code == cls._exists_error:
                return False
            
            raise
        
        return True

    @classmethod
    async def exists(cls, path: PathModel, type: str | None = None) -> bool:
        """
        Check if a file or directory exists at the specified path.
        """
        try:
            if path.protocol == 's3':
                # s3 has no folders, the bucket stands in for the storage folder
                if type != 'd':
                    raise FsError('Only buckets can be checked on s3')
                
                return await asyncio.to_thread(cls._s3_bucket_exists, path)
            
            if path.protocol == 'sftp':
                # an sftp host has no shell, cd only succeeds on a directory (also through a symlink)
                if type != 'd':
                    raise FsError('Only directories can be checked over sftp')
                
                output = await cls._sftp(path, f'cd "/"\ncd {cls._sftp_quote(path.path)}\npwd')
                directory = next((line.removeprefix('Remote working directory: ') for line in output.splitlines() if line.startswith('Remote working directory: ')), None)
                
                # anything but the expected answer counts as missing, so an unexpected output never looks like a folder
                return directory is not None and (directory != '/' or path.path.rstrip('/') == '')
            elif type == 'd':
                await cls._exec(path, ["test", "-d", path.path])
            elif type == 'f':
                await cls._exec(path, ["test", "-f", path.path])
            else:
                await cls._exec(path, ["test", "-e", path.path])
        except CmdExecProcessError as e:
            cls._raise_connection_error(path, e)
            return False
        
        return True
    
    @classmethod
    async def symlink(cls, path: PathModel, target: str) -> None:
        """
        Create or replace a symlink at the specified path pointing to target.
        """
        await cls._exec(path, ["ln", "-sfn", target, path.path])

    @classmethod
    async def readlink(cls, path: PathModel) -> str | None:
        """
        Return the target of the symlink at the specified path, or None if it is not a symlink.
        """
        try:
            return await cls._exec(path, ["readlink", path.path])
        except CmdExecProcessError as e:
            cls._raise_connection_error(path, e)
            return None

    @classmethod
    async def _exec(cls, path: PathModel, cmd: list, *, strip: bool = True) -> str:
        if path.protocol not in ('local_fs', 'ssh'):
            raise FsError(f'Unsupported protocol "{path.protocol}"')
        
        # remote paths reuse ssh connections since storage operations run many short commands
        return await CmdExec.exec(cmd, host=path.host, reuse_ssh=True, strip=strip)
    
    @classmethod
    async def wait_mounted(cls, path: str, process: asyncio.Task) -> bool:
        """
        Wait until the mount program running as process has mounted the local path. Returns False if it stopped first.
        """
        while not os.path.ismount(path):
            if process.done():
                # a failed program raises its error here
                await process
                return False
            
            await asyncio.sleep(0.5)
        
        return True
    
    @classmethod
    async def _sftp(cls, path: PathModel, command: str) -> str:
        """
        Run sftp commands on the host of path, for hosts that only allow file access (no shell).
        Batch mode would refuse passwords, without it a failed command isn't reported: callers check the output.
        """
        host = path.host
        cmd_prefix, ssh_opts = CmdExec.gen_ssh_opts(host, reuse=True)
        # sftp takes the port as -P, its other options are the ssh ones
        sftp_opts = ['-P' if opt == '-p' else opt for opt in ssh_opts]
        
        output = await CmdExec.exec([*cmd_prefix, 'sftp', '-q', *sftp_opts, CmdExec.gen_ssh_remote(host)], input=command, env=CmdExec.gen_ssh_env(host))
        
        # sftp echoes each command before its output
        return '\n'.join(line for line in output.splitlines() if not line.startswith('sftp> '))
    
    @classmethod
    def _s3_bucket_exists(cls, path: PathModel) -> bool:
        # only s3 storages need botocore, so other commands don't pay for importing it
        import botocore.config
        import botocore.exceptions
        import botocore.session
        
        host = path.host
        bucket = path.path.strip('/').split('/')[0]
        # like restic's client: virtual host style on aws, path style on other s3 providers
        # a silent endpoint gives up like ssh does (ConnectTimeout=30), not after botocore's minutes of retries
        config = botocore.config.Config(s3={'addressing_style': 'virtual' if host.host.endswith('amazonaws.com') else 'path'}, connect_timeout=30, retries={'total_max_attempts': 2})
        # the system's certificates like restic, unless AWS_CA_BUNDLE is set
        verify = os.environ.get('AWS_CA_BUNDLE') or ssl.get_default_verify_paths().cafile or True
        # without keys in the config, botocore finds them like restic does (environment, ~/.aws/credentials)
        client = botocore.session.get_session().create_client('s3', endpoint_url=f'https://{host.host}' + (f':{host.port}' if host.port else ''), region_name=path.params.get('region'), aws_access_key_id=host.user, aws_secret_access_key=host.password, config=config, verify=verify)
        
        try:
            client.head_bucket(Bucket=bucket)
        except botocore.exceptions.ClientError as e:
            code = e.response.get('Error', {}).get('Code')
            
            if code in ('404', 'NoSuchBucket'):
                return False
            
            if code in ('403', 'AccessDenied'):
                raise FsError(f'The keys can\'t access bucket "{bucket}"')
            
            raise FsError(f'Bucket "{bucket}" could not be checked: {e}')
        except botocore.exceptions.BotoCoreError as e:
            # an unreachable endpoint must never look like a missing bucket
            raise FsError(f'Bucket "{bucket}" could not be checked: {e}')
        
        return True
    
    @classmethod
    def _sftp_quote(cls, value: str) -> str:
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'
    
    @classmethod
    def _raise_connection_error(cls, path: PathModel, error: CmdExecProcessError) -> None:
        # a failed command means the answer is negative, a failed connection or login means there is no answer
        if path.protocol in ('ssh', 'sftp') and (error.code == cls._ssh_connection_error or (path.host.password and error.code in cls._sshpass_login_errors)):
            raise error