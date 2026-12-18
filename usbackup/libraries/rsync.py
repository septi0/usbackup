import re
import logging
from usbackup.libraries.cmd_exec import CmdExec, CmdExecProcessError
from usbackup.models.path import PathModel

__all__ = ['Rsync']


class Rsync:
    # selinux labels and system.* (e.g. TrueNAS NFSv4 ACLs) belong to the host they come from, and any xattr filter turns off rsync's own skipping of system.*
    _xattr_filters: list[str] = ['-x security.selinux', '-x system.*']
    # what every copy of a backup keeps: owners (as numbers, never mapped to this server's users), modes, times, hard links, ACLs, xattrs and the holes of sparse files
    _preserve_options: list[str | tuple] = ['archive', 'numeric-ids', 'hard-links', 'acls', 'xattrs', 'sparse', *[('filter', rule) for rule in _xattr_filters]]
    # exit code for source files that vanished during the transfer
    _vanished: int = 24
    # a line of --out-format '%i %n': what was done, the type, what differs (blank when nothing does) and the name
    _item_line: re.Pattern = re.compile(r'([<>ch.])([fdLDS])(.{9}) (.+)')

    @classmethod
    async def copy(cls, src: PathModel, dst: PathModel, *, relative: bool, exclude: list[str], link_dest: PathModel | None, bwlimit: int | None, live_source: bool, reuse_ssh: bool, list_files: bool) -> tuple[str, str, dict[str, bool]]:
        """
        Copy src to dst with rsync, at most one side remote. Returns rsync's stats, a warning, set only when files of a live source vanished,
        and with list_files the files of the copy by name, True for the ones hard-linked to link_dest.
        """
        options: list[str | tuple] = [*cls._preserve_options]

        if relative:
            options.append('relative')

        options += [('exclude', pattern) for pattern in exclude]

        if bwlimit:
            options.append(('bwlimit', str(bwlimit)))

        if link_dest:
            options.append(('link-dest', link_dest.path))

        if dst.protocol == 'ssh':
            # a remote receiver would otherwise try to remove the labels of the folders it creates
            options += [('remote-option', f'--filter={rule}') for rule in cls._xattr_filters]

        cmd_options = CmdExec.parse_cmd_options(options)
        cmd_prefix = []
        src_path = src.path
        dst_path = dst.path
        remote = None

        if src.protocol == 'ssh':
            src_path = f'{CmdExec.gen_ssh_remote(src.host)}:{src_path}'
            remote = src.host
        elif dst.protocol == 'ssh':
            dst_path = f'{CmdExec.gen_ssh_remote(dst.host)}:{dst_path}'
            remote = dst.host

        if remote:
            cmd_prefix, ssh_opts = CmdExec.gen_ssh_opts(remote, reuse=reuse_ssh)

            if ssh_opts:
                cmd_options += ['--rsh', f'ssh {" ".join(ssh_opts)}']

        if list_files:
            # given twice, it also lists unchanged files
            cmd_options += ['--itemize-changes', '--itemize-changes', '--out-format', '%i %n']
        # the list of copied files is only logged at DEBUG, otherwise it would only take memory
        elif logging.getLogger().isEnabledFor(logging.DEBUG):
            cmd_options += ['--out-format', '%t %i %f']

        cmd_options.append('--stats')

        warning = ''

        try:
            output = await CmdExec.exec([*cmd_prefix, 'rsync', *cmd_options, src_path, dst_path], env=CmdExec.gen_ssh_env(remote) if remote else None)
        except CmdExecProcessError as e:
            # files deleted while being copied (e.g. rotated logs) just aren't in the version, nothing is missing
            if not live_source or e.code != cls._vanished:
                raise

            output, warning = e.output, str(e)

        stats, files = cls.parse_items(output) if list_files else (output, {})

        return stats, warning, files

    @classmethod
    def parse_items(cls, output: str) -> tuple[str, dict[str, bool]]:
        """
        Split the output of a copy with list_files into its stats, with the lines of what changed, and its files.
        """
        stats = []
        files = {}

        for line in output.split('\n'):
            match = cls._item_line.fullmatch(line)
            unchanged = bool(match) and not match[3].strip()

            if match and match[2] == 'f':
                files[cls._unescape(match[4]).lstrip('/')] = unchanged and match[1] == 'h'

            if not unchanged:
                stats.append(line)

        return '\n'.join(stats), files

    @staticmethod
    def _unescape(name: str) -> str:
        # rsync prints the bytes it can't show as \#ooo, also single bytes of a UTF-8 character
        if '\\#' not in name:
            return name

        raw = re.sub(rb'\\#([0-3][0-7]{2})', lambda byte: bytes([int(byte[1], 8)]), name.encode('utf-8', errors='surrogateescape'))

        return raw.decode('utf-8', errors='surrogateescape')
