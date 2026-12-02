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

    @classmethod
    async def copy(cls, src: PathModel, dst: PathModel, *, relative: bool, exclude: list[str], link_dest: PathModel | None, bwlimit: int | None, live_source: bool, reuse_ssh: bool) -> tuple[str, str]:
        """
        Copy src to dst with rsync, at most one side remote. Returns rsync's stats and a warning, set only when files of a live source vanished.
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

        # the list of copied files is only logged at DEBUG, otherwise it would only take memory
        if logging.getLogger().isEnabledFor(logging.DEBUG):
            cmd_options += ['--out-format', '%t %i %f']

        cmd_options.append('--stats')

        try:
            return await CmdExec.exec([*cmd_prefix, 'rsync', *cmd_options, src_path, dst_path], env=CmdExec.gen_ssh_env(remote) if remote else None), ''
        except CmdExecProcessError as e:
            # files deleted while being copied (e.g. rotated logs) just aren't in the version, nothing is missing
            if not live_source or e.code != cls._vanished:
                raise

            return str(e), str(e)
