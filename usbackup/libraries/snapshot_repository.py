import asyncio
import datetime
from abc import ABC, abstractmethod
from usbackup.libraries.cleanup_queue import CleanupQueue
from usbackup.models.path import PathModel

__all__ = ['SnapshotRepository', 'SnapshotRepositoryError', 'RepositoryLockedError', 'Snapshot', 'BackupSummary']

class SnapshotRepositoryError(Exception):
    pass

class RepositoryLockedError(SnapshotRepositoryError):
    pass

class Snapshot:
    def __init__(self, id: str, date: datetime.datetime) -> None:
        self._id: str = id
        self._date: datetime.datetime = date

    @property
    def id(self) -> str:
        return self._id

    @property
    def date(self) -> datetime.datetime:
        return self._date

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

    def __init__(self, location: PathModel, password: str, source: str) -> None:
        self._location: PathModel = location
        self._password: str = password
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
    def check_requirements(cls) -> None:
        """
        Fail with a SnapshotRepositoryError if the backend can't run on this server, e.g. its tool is too old.
        """

    @abstractmethod
    async def exists(self) -> bool:
        """
        Only the backend's own "not found" is False, any other problem (unreachable, wrong password) raises.
        """

    @abstractmethod
    async def init(self) -> None:
        """
        Create the repository and its missing parent folders.
        """

    @abstractmethod
    async def snapshots(self) -> list[Snapshot]:
        pass

    @abstractmethod
    async def backup(self, src: PathModel, date: datetime.datetime, *, bwlimit: int | None = None) -> BackupSummary:
        """
        Save the local folder src as a snapshot dated date, completely or not at all.
        """

    @abstractmethod
    async def ls(self, snapshot_id: str, path: str) -> list[str]:
        """
        Path and what it directly contains in the snapshot, relative to the version (its root is ''), empty if path isn't there.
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
    async def forget(self, snapshot_id: str) -> None:
        pass

    @abstractmethod
    async def prune(self) -> None:
        """
        Free the space of forgotten snapshots.
        """

    @abstractmethod
    async def check(self) -> None:
        pass
