from usbackup.libraries.cmd_exec import CmdExec
from usbackup.models.host import HostModel
from usbackup.models.path import PathModel

__all__ = ["FsTransfer", "FsTransferError"]


class FsTransferError(Exception):
    """
    Custom exception for transfer errors.
    """

    pass


class FsTransfer:
    # selinux labels and system.* (e.g. TrueNAS NFSv4 ACLs) belong to the host they come from, and any xattr filter turns off rsync's own skipping of system.*
    xattr_filters: list[str] = ['-x security.selinux', '-x system.*']
    # what every copy of a backup keeps: owners (as numbers, never mapped to this server's users), modes, times, hard links, ACLs, xattrs and the holes of sparse files
    preserve_options: list[str | tuple] = ['archive', 'numeric-ids', 'hard-links', 'acls', 'xattrs', 'sparse', *[('filter', rule) for rule in xattr_filters]]
    
    @classmethod
    async def rsync(cls, src: PathModel, dst: PathModel, *, options: list = [], reuse_ssh: bool = False) -> str:
        """
        Copy a file or directory from src to dst using rsync.
        """
        if src.protocol not in ["local_fs", "ssh"]:
            raise FsTransferError(f"Unsupported protocol {src.protocol} for source path")

        if dst.protocol not in ["local_fs", "ssh"]:
            raise FsTransferError(f"Unsupported protocol {dst.protocol} for destination path")

        if src.protocol == "ssh" and dst.protocol == "ssh":
            raise FsTransferError("Cannot copy from remote to remote")

        cmd_options = CmdExec.parse_cmd_options(options)
        cmd_prefix = []
        src_path = src.path
        dst_path = dst.path
        remote = None

        if src.protocol == "ssh":
            src_path = f"{src.host.host}:{src_path}"
            if src.host.user is not None:
                src_path = f"{src.host.user}@{src_path}"
            remote = src.host
        elif dst.protocol == "ssh":
            dst_path = f"{dst.host.host}:{dst_path}"
            if dst.host.user is not None:
                dst_path = f"{dst.host.user}@{dst_path}"
            remote = dst.host

        if remote:
            cmd_prefix, ssh_opts = CmdExec.gen_ssh_opts(remote, reuse=reuse_ssh)

            if ssh_opts:
                cmd_options += ["--rsh", f'ssh {" ".join(ssh_opts)}']

        cmd_options += ["--out-format", "%t %i %f", "--stats"]

        return await CmdExec.exec([*cmd_prefix, "rsync", *cmd_options, src_path, dst_path], env=CmdExec.gen_ssh_env(remote) if remote else None)

    @classmethod
    async def stream(cls, cmd: list, host: HostModel, dst: PathModel, *, ok_codes: tuple[int, ...] = (), reuse_ssh: bool = False) -> str:
        """
        Write the output of cmd, run on host, into the file at dst. Each side can be local or remote.
        Exit codes of cmd in ok_codes count as success, its error output is then returned as a warning.
        """
        # the path is passed as an argument so it is never interpreted by the shell
        return await CmdExec.pipe(cmd, ["sh", "-c", 'cat > "$1"', "sh", dst.path], src_host=host, dst_host=dst.host, src_ok_codes=ok_codes, reuse_ssh=reuse_ssh)

    @classmethod
    async def copy(cls, src: PathModel, dst: PathModel, *, reuse_ssh: bool = False) -> None:
        """
        Copy the file at src to dst. Each side can be local or remote.
        """
        await cls.stream(["cat", src.path], src.host, dst, reuse_ssh=reuse_ssh)
