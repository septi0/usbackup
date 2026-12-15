import asyncio
import datetime
import logging
from abc import ABC, abstractmethod
from usbackup.libraries.cleanup_queue import CleanupQueue
from usbackup.libraries.fs import Entry
from usbackup.libraries.stream_transform import StreamTransform
from usbackup.models.path import PathModel
from usbackup.models.host import HostModel

__all__ = ['SnapshotRepository', 'SnapshotRepositoryError', 'RepositoryLockedError', 'RepositoryMissingError', 'Snapshot', 'BackupSummary']

class SnapshotRepositoryError(Exception):
    pass

class RepositoryLockedError(SnapshotRepositoryError):
    pass

# only the backend's own "not found", any other problem (unreachable, wrong password) is a SnapshotRepositoryError
class RepositoryMissingError(SnapshotRepositoryError):
    pass

class Snapshot:
    def __init__(self, id: str, date: datetime.datetime, *, tags: list[str] | None = None, paths: list[str] | None = None, size: int | None = None) -> None:
        self._id: str = id
        self._date: datetime.datetime = date
        self._tags: list[str] = tags or []
        self._paths: list[str] = paths or []
        # the bytes the snapshot was made of, None if the backend doesn't say
        self._size: int | None = size

    @property
    def id(self) -> str:
        return self._id

    @property
    def date(self) -> datetime.datetime:
        return self._date

    @property
    def tags(self) -> list[str]:
        return self._tags

    @property
    def paths(self) -> list[str]:
        return self._paths

    @property
    def size(self) -> int | None:
        return self._size

    def tag(self, name: str) -> str | None:
        """
        The value of a NAME=VALUE tag.
        """
        return next((tag.split('=', 1)[1] for tag in self._tags if tag.startswith(f'{name}=')), None)

class BackupSummary:
    # a backend may not report every count, missing ones are None
    def __init__(self, snapshot_id: str, *, files_new: int | None = None, files_changed: int | None = None, bytes_added: int | None = None) -> None:
        self._snapshot_id: str = snapshot_id
        self._files_new: int | None = files_new
        self._files_changed: int | None = files_changed
        self._bytes_added: int | None = bytes_added

    @property
    def snapshot_id(self) -> str:
        return self._snapshot_id

    @property
    def files_new(self) -> int | None:
        return self._files_new

    @property
    def files_changed(self) -> int | None:
        return self._files_changed

    @property
    def bytes_added(self) -> int | None:
        return self._bytes_added

    def __str__(self) -> str:
        counts = [f'{self._files_new} new' if self._files_new is not None else None, f'{self._files_changed} changed files' if self._files_changed is not None else None, f'{self._bytes_added / 1048576:.1f} MiB added' if self._bytes_added is not None else None]
        details = ', '.join(count for count in counts if count)

        return f'Snapshot {self._snapshot_id[:8]} saved' + (f': {details}' if details else '')

class SnapshotRepository(ABC):
    """
    The repository holding the versions of one source as snapshots, kept by a backup tool (the backend).
    """
    # the repository folder inside a source's repositories folder, named after the backend
    name: str = ''
    # whether the backend can only back up when UsBackup runs as root
    needs_root: bool = False
    # set by the manager, see configure()
    cache_dir: str | None = None
    lock_dir: str | None = None
    run_dir: str | None = None

    def __init__(self, location: PathModel, password: str | None, source: str) -> None:
        self._location: PathModel = location
        # None for a repository without a password
        self._password: str | None = password
        self._source: str = source

    @property
    def location(self) -> PathModel:
        return self._location

    @classmethod
    def configure(cls, *, cache_dir: str, lock_dir: str, run_dir: str) -> None:
        # set on the base class, so every backend shares them
        SnapshotRepository.cache_dir = cache_dir
        SnapshotRepository.lock_dir = lock_dir
        SnapshotRepository.run_dir = run_dir

    @classmethod
    @abstractmethod
    def required_tools(cls) -> list[str]:
        """
        Tools the backend runs on the backup server.
        """

    @classmethod
    @abstractmethod
    def check_requirements(cls) -> str | None:
        """
        Fail with a SnapshotRepositoryError if the backend can't run on this server, e.g. its tool is too old.
        Returns a warning when it runs but a newer tool is recommended.
        """

    @abstractmethod
    async def init(self) -> None:
        """
        Create the repository and its missing parent folders.
        """

    @abstractmethod
    async def snapshots(self) -> list[Snapshot]:
        """
        The snapshots of the source, RepositoryMissingError if the repository doesn't exist.
        """

    @abstractmethod
    async def backup(self, src: PathModel, date: datetime.datetime, *, bwlimit: int | None = None) -> BackupSummary:
        """
        Save the local folder src as a snapshot dated date, completely or not at all.
        """

    @abstractmethod
    async def backup_stream(self, cmd: list, host: HostModel, name: str, date: datetime.datetime, tags: list[str], transform: StreamTransform | None, *, ok_codes: tuple[int, ...] = ()) -> tuple[BackupSummary, str]:
        """
        Save the output of cmd, run on host, through transform as the file name of a snapshot dated date, completely or not at all.
        Exit codes of cmd in ok_codes count as success, its error output is then returned as a warning.
        """

    @abstractmethod
    async def dump(self, snapshot_id: str, path: str, target: str, transform: StreamTransform | None) -> None:
        """
        Write the file path of the snapshot through transform into the new local file target, or to stdout when target is -.
        path is relative to the version, or absolute for the file of a stream snapshot (see backup_stream).
        """

    @abstractmethod
    async def copy(self, source: 'SnapshotRepository', snapshot_ids: list[str]) -> None:
        """
        Copy snapshots of the local repository source, of the same backend, into this one.
        """

    @abstractmethod
    async def ls(self, snapshot_id: str, path: str) -> list[Entry]:
        """
        Path and what it directly contains in the snapshot, named relative to the version (its root is ''), empty if path isn't there.
        """

    @abstractmethod
    async def restore(self, snapshot_id: str, path: str, include: str, target: str) -> None:
        """
        Restore path of the snapshot into the local folder target, or only include (relative to path) when given.
        """

    @abstractmethod
    async def mount(self, snapshot_id: str, path: str, mountpoint: str, cleanup: CleanupQueue) -> tuple[str, asyncio.Future]:
        """
        Make path of the snapshot readable in a local folder, for the caller to show at mountpoint. Returns that folder and what to wait for while it stays mounted.
        """

    @abstractmethod
    async def forget(self, snapshot_ids: list[str]) -> None:
        """
        Remove the snapshots together, in one operation.
        """

    @abstractmethod
    async def prune(self) -> None:
        """
        Free the space of forgotten snapshots.
        """

    @abstractmethod
    async def check(self) -> None:
        pass

    @abstractmethod
    async def verify(self, part: int, parts: int, *, bwlimit: int | None = None) -> None:
        """
        Read back the stored data and check it against its checksums: all of it, or the part-th of parts (from 1).
        bwlimit limits the download in KiB/s.
        """

    async def maintain(self, logger: logging.Logger, label: str = '') -> None:
        """
        Prune, then check the repository. A step finding it locked is skipped until the next run.
        """
        for name, action in (('prune', self.prune), ('check', self.check)):
            logger.info(f'Running {self.name} {name}{label}')

            try:
                await action()
            except RepositoryLockedError as e:
                # a restore or mount reads the repository, the next run does it instead
                logger.warning(f'Repository is locked, {self.name} {name} skipped until the next run. {e}')
