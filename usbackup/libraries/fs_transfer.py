from usbackup.libraries.cmd_exec import CmdExec
from usbackup.libraries.rsync import Rsync
from usbackup.models.host import HostModel
from usbackup.models.path import PathModel

__all__ = ["FsTransfer", "FsTransferError"]


class FsTransferError(Exception):
    pass


class FsTransfer:
    # commands that compress a stream for stream(compress=...), all write to stdout
    _compressors: dict[str, str] = {'zstd': 'zstd -q -c', 'gzip': 'gzip -c'}

    @classmethod
    async def copy_tree(cls, src: PathModel, dst: PathModel, *, relative: bool = False, exclude: list[str] = [], link_dest: PathModel | None = None, bwlimit: int | None = None, live_source: bool = False, reuse_ssh: bool = False, list_files: bool = False) -> tuple[str, str, dict[str, bool]]:
        """
        Copy a file or folder (its contents with a trailing slash on src) to dst, keeping all metadata. Each side can be local or remote, not both.
        Returns the transfer stats, a warning, set only when files of a live_source vanished while it was read,
        and with list_files the files of the copy by name, True for the ones hard-linked to link_dest.
        """
        if src.protocol not in ["local_fs", "ssh"]:
            raise FsTransferError(f"Unsupported protocol {src.protocol} for source path")

        if dst.protocol not in ["local_fs", "ssh"]:
            raise FsTransferError(f"Unsupported protocol {dst.protocol} for destination path")

        if src.protocol == "ssh" and dst.protocol == "ssh":
            raise FsTransferError("Cannot copy from remote to remote")

        return await Rsync.copy(src, dst, relative=relative, exclude=exclude, link_dest=link_dest, bwlimit=bwlimit, live_source=live_source, reuse_ssh=reuse_ssh, list_files=list_files)

    @classmethod
    async def stream(cls, cmd: list, host: HostModel, dst: PathModel, *, ok_codes: tuple[int, ...] = (), compress: str | None = None, reuse_ssh: bool = False) -> str:
        """
        Write the output of cmd, run on host, into the file at dst, compressed where dst is when compress is zstd or gzip. Each side can be local or remote.
        Exit codes of cmd in ok_codes count as success, its error output is then returned as a warning.
        """
        # compressed on the writing side, so a failing cmd is never hidden behind a successful compressor
        writer = cls._compressors[compress] if compress else 'cat'

        # the path is passed as an argument so it is never interpreted by the shell
        return await CmdExec.pipe(cmd, ["sh", "-c", f'{writer} > "$1"', "sh", dst.path], src_host=host, dst_host=dst.host, src_ok_codes=ok_codes, reuse_ssh=reuse_ssh)
