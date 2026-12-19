import os
import filecmp
import logging
import posixpath
import unicodedata
from abc import ABC, abstractmethod
from typing import AsyncIterable, Iterable
from usbackup.libraries.fs import Fs
from usbackup.libraries.fs_transfer import FsTransfer
from usbackup.models.host import HostModel
from usbackup.models.path import PathModel
from usbackup.models.version import BackupVersionModel
from usbackup.services.handler_snapshots import HandlerSnapshots

__all__ = ['VersionWriter', 'VersionWriterError', 'PlainVersionWriter', 'DeduplicatedVersionWriter']

class VersionWriterError(Exception):
    pass

class VersionWriter(ABC):
    """
    Where a backup handler writes its part of a version, in the handler's format. The handler only gives names inside its part,
    the writer knows the destination, the previous version and how unchanged data is kept. With incremental, which the handler
    offers as a choice of its format, data identical to the previous version's is hard-linked to it instead of taking space again.
    """
    def __init__(self, version: BackupVersionModel, previous: BackupVersionModel | None, host: HostModel, handler: str, id: str, *, logger: logging.Logger) -> None:
        self._version: BackupVersionModel = version
        self._previous_version: BackupVersionModel | None = previous
        self._host: HostModel = host
        self._handler: str = handler
        self._id: str = id
        self._logger: logging.Logger = logger
        # the files written so far by name, True for the ones hard-linked to the previous version's
        self._files: dict[str, bool] = {}

    @property
    def files(self) -> dict[str, bool]:
        """
        The files written into the version folder by their name in it, True for the ones hard-linked to the previous version's.
        """
        return {f'{self._handler}/{name}': unchanged for name, unchanged in self._files.items()}

    @property
    def version(self) -> str:
        """
        The name of the version being written.
        """
        return self._version.version

    @property
    def previous_version(self) -> str | None:
        """
        The name of the version unchanged data is kept from, None on a first run.
        """
        return self._previous_version.version if self._previous_version else None

    @property
    def id(self) -> str:
        """
        A short id of the handler's data, the same in every run for a source, handler and storage, e.g. to name what the handler keeps on the host.
        """
        return self._id

    async def prepare(self) -> None:
        """
        Get the handler's part of the version ready, before the handler runs.
        """

    @abstractmethod
    async def stream(self, cmd: list, name: str, *, ok_codes: tuple[int, ...] = (), transform: str | None = None, compress: str | None = None) -> str:
        """
        Store the output of cmd, run on the source host, as the file name. Exit codes of cmd in ok_codes count as success, its error output is then returned as a warning.
        compress (zstd or gzip) compresses on the backup server, a transform (one of the handler's transforms) only applies where data is deduplicated.
        """

    async def copy_file(self, path: str, name: str) -> None:
        """
        Store the content of the file path of the source host as the file name.
        """
        await self.stream(['cat', path], name)

    @abstractmethod
    async def copy_tree(self, src: str, *, relative: bool = False, exclude: list[str] = [], bwlimit: int | None = None, live_source: bool = False, incremental: bool = False) -> tuple[str, str]:
        """
        Copy the file or folder src of the source host into the handler's part, keeping all metadata (see FsTransfer.copy_tree). Returns the stats and a warning.
        """

    @abstractmethod
    async def write(self, name: str, data: bytes | AsyncIterable[bytes], *, mtime: float | None = None, incremental: bool = False) -> None:
        """
        Store data as the file name, dated mtime (seconds since the epoch) when given.
        """

    @abstractmethod
    async def unchanged(self, name: str, size: int | None = None, mtime: float | None = None) -> bool:
        """
        Keep the previous version's file name when its size and date match, so the handler doesn't fetch it again. Returns whether it did.
        Without a size and date, the handler knows the file is unchanged and it is kept as it is.
        """

    @abstractmethod
    async def previous_files(self) -> list[str]:
        """
        The names of the files directly in the handler's part of the previous version, empty on a first run.
        """

    def _check_name(self, name: str) -> str:
        # names can come from a host (e.g. an FTP listing), they never leave the handler's part
        normalized = posixpath.normpath(name) if name else ''

        if normalized in ('', '.') or posixpath.isabs(normalized) or normalized.split('/')[0] == '..':
            raise VersionWriterError(f'The "{self._handler}" handler gave an unsafe file name "{name}", refusing to write it')

        return normalized

class PlainVersionWriter(VersionWriter):
    """
    Writes into the handler's folder of the version. A version being backed up is always on a local storage.
    """
    def __init__(self, version: BackupVersionModel, previous: BackupVersionModel | None, host: HostModel, handler: str, id: str, *, logger: logging.Logger) -> None:
        super().__init__(version, previous, host, handler, id, logger=logger)

        self._dest: PathModel = version.path.join(handler)
        self._previous: PathModel | None = previous.path.join(handler) if previous else None

    @property
    def files(self) -> dict[str, bool]:
        files = super().files

        # some file systems (e.g. ZFS with normalization) keep both spellings of a name as one file, so it can hold the content of the other one
        for name in self._spelled_twice(files):
            folder, base = os.path.split(self._version.path.join(name).path)

            if base in os.listdir(folder):
                files[name] = False
            else:
                del files[name]

        return files

    async def prepare(self) -> None:
        # a handler that ran shows up in the version even when it had nothing to write
        if not await Fs.exists(self._dest, 'd'):
            self._logger.info(f'Creating handler directory "{self._dest}"')
            await Fs.mkdir(self._dest)

        if self._previous:
            self._logger.info(f'Using "{self._previous}" for unchanged data')

    async def stream(self, cmd: list, name: str, *, ok_codes: tuple[int, ...] = (), transform: str | None = None, compress: str | None = None) -> str:
        # a plain version keeps the original files, a transform only helps deduplication
        warning = await FsTransfer.stream(cmd, self._host, self._path(name), ok_codes=ok_codes, compress=compress)
        self._files[self._check_name(name)] = False

        return warning

    async def copy_tree(self, src: str, *, relative: bool = False, exclude: list[str] = [], bwlimit: int | None = None, live_source: bool = False, incremental: bool = False) -> tuple[str, str]:
        link_dest = self._previous if incremental else None

        stats, warning, files = await FsTransfer.copy_tree(PathModel(path=src, host=self._host), self._dest, relative=relative, exclude=exclude, link_dest=link_dest, bwlimit=bwlimit, live_source=live_source, list_files=True)

        for name, unchanged in files.items():
            # for a file already copied from an overlapping src, unchanged means since that copy
            self._files[name] = self._is_previous_file(name) if name in self._files else unchanged

        return stats, warning

    async def write(self, name: str, data: bytes | AsyncIterable[bytes], *, mtime: float | None = None, incremental: bool = False) -> None:
        path = self._path(name).path

        with open(path, 'wb') as file:
            if isinstance(data, (bytes, bytearray)):
                file.write(data)
            else:
                async for block in data:
                    file.write(block)

        if mtime is not None:
            os.utime(path, (mtime, mtime))

        self._files[self._check_name(name)] = incremental and self._link_if_unchanged(name, mtime=mtime)

    async def unchanged(self, name: str, size: int | None = None, mtime: float | None = None) -> bool:
        previous = self._previous_file(name)

        if not previous or not os.path.isfile(previous):
            return False

        stat = os.stat(previous)

        # dates with a precision of a second, like most servers list them
        if (size is not None and stat.st_size != size) or (mtime is not None and abs(stat.st_mtime - mtime) > 1):
            return False

        os.link(previous, self._path(name).path)
        self._files[self._check_name(name)] = True

        return True

    async def previous_files(self) -> list[str]:
        if not self._previous or not os.path.isdir(self._previous.path):
            return []

        return sorted(entry.name for entry in os.scandir(self._previous.path) if entry.is_file(follow_symlinks=False))

    def _path(self, name: str) -> PathModel:
        path = self._dest.join(self._check_name(name))
        os.makedirs(os.path.dirname(path.path), exist_ok=True)

        return path

    @staticmethod
    def _spelled_twice(names: Iterable[str]) -> list[str]:
        """
        The names that only differ in how Unicode stores their characters, e.g. ä as one character or as an a with a combining mark.
        """
        spellings = {}

        for name in names:
            # ASCII has a single spelling
            if not name.isascii():
                spellings.setdefault(unicodedata.normalize('NFC', name), []).append(name)

        return [name for spelled in spellings.values() if len(spelled) > 1 for name in spelled]

    def _previous_file(self, name: str) -> str | None:
        return self._previous.join(self._check_name(name)).path if self._previous else None

    def _is_previous_file(self, name: str) -> bool:
        previous = self._previous_file(name)

        return previous is not None and os.path.isfile(previous) and os.path.samefile(previous, self._path(name).path)

    def _link_if_unchanged(self, name: str, *, mtime: float | None = None) -> bool:
        previous = self._previous_file(name)
        path = self._dest.join(self._check_name(name)).path

        # compares sizes first and stops at the first different block, so only identical files are read completely
        if not previous or not os.path.isfile(previous) or not filecmp.cmp(previous, path, shallow=False):
            return False

        # a file written with its own date keeps it, the previous file must have the same one
        if mtime is not None and abs(os.stat(previous).st_mtime - mtime) > 1:
            return False

        temp_path = f'{path}.link'

        os.link(previous, temp_path)
        os.replace(temp_path, path)

        self._logger.info(f'"{name}" is unchanged, hard-linked to the previous version')

        return True

class DeduplicatedVersionWriter(VersionWriter):
    """
    Writes each file as a snapshot of the source's repository, which stores unchanged data only once.
    """
    def __init__(self, snapshots: HandlerSnapshots, version: BackupVersionModel, previous: BackupVersionModel | None, host: HostModel, handler: str, id: str, *, logger: logging.Logger) -> None:
        super().__init__(version, previous, host, handler, id, logger=logger)

        self._snapshots: HandlerSnapshots = snapshots

    async def stream(self, cmd: list, name: str, *, ok_codes: tuple[int, ...] = (), transform: str | None = None, compress: str | None = None) -> str:
        # compressed data changes completely with every change, the repository compresses by itself
        if compress:
            raise VersionWriterError(f'The "{self._handler}" handler can\'t compress with "format: deduplicated"')

        summary, warning = await self._snapshots.write(self._version, self._handler, cmd, self._host, self._check_name(name), transform, ok_codes=ok_codes)
        self._logger.info(f'{name}: {summary}')

        return warning

    async def copy_tree(self, src: str, *, relative: bool = False, exclude: list[str] = [], bwlimit: int | None = None, live_source: bool = False, incremental: bool = False) -> tuple[str, str]:
        raise self._unsupported('copy_tree')

    async def write(self, name: str, data: bytes | AsyncIterable[bytes], *, mtime: float | None = None, incremental: bool = False) -> None:
        raise self._unsupported('write')

    async def unchanged(self, name: str, size: int | None = None, mtime: float | None = None) -> bool:
        raise self._unsupported('unchanged')

    async def previous_files(self) -> list[str]:
        raise self._unsupported('previous_files')

    def _unsupported(self, method: str) -> VersionWriterError:
        # added when a handler with "format: deduplicated" needs it
        return VersionWriterError(f'"format: deduplicated" can\'t {method} yet, the "{self._handler}" handler can only stream')
