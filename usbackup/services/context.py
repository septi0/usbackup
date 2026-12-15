import re
import asyncio
import hashlib
import logging
import datetime
from abc import ABC, abstractmethod
from usbackup.libraries.cmd_exec import CmdExec
from usbackup.libraries.cleanup_queue import CleanupQueue
from usbackup.libraries.fs import Fs, Entry
from usbackup.models.source import SourceModel
from usbackup.models.storage import StorageModel
from usbackup.models.host import HostModel
from usbackup.models.handler_base import HandlerBaseModel
from usbackup.models.version import BackupVersionModel
from usbackup.models.path import PathModel
from usbackup.services.handler_snapshots import HandlerSnapshots
from usbackup.exceptions import UsBackupRuntimeError

__all__ = ['ContextService']

class ContextService(ABC):
    """
    A source on a storage. Each storage format has its own context, which lists, writes, removes, restores and mounts its versions.
    """
    # a restore takes the source lock, so the version it reads can't be pruned meanwhile
    read_lock: bool = True
    # a version is written completely or not at all, so a failed run leaves nothing to remove
    atomic_versions: bool = False
    # the checksums of a plain version's files, inside it and copied with it
    checksums_file: str = 'checksums.sha256'

    def __init__(self, source: SourceModel, storage: StorageModel, *, logger: logging.Logger):
        self._logger: logging.Logger = logger

        self._name: str = source.name
        self._host: HostModel = source.host
        self._handlers: list[HandlerBaseModel] = source.handlers
        self._storage_name: str = storage.name
        self._storage_path: PathModel = storage.path
        self._destination: PathModel = storage.path.join(source.name)
        self._version_format: str = '%Y_%m_%d-%H_%M_%S'
        self._versions: list[BackupVersionModel] = []
        self._cache_generated: bool = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def host(self) -> HostModel:
        return self._host

    @property
    def handlers(self) -> list[HandlerBaseModel]:
        return self._handlers

    @property
    def destination(self) -> PathModel:
        return self._destination

    @property
    def handler_snapshots(self) -> HandlerSnapshots:
        # set by each format's context
        return self._snapshots

    def handler_id(self, handler: str) -> str:
        """
        A short id of a handler's data on this storage, the same in every run and config order, e.g. to name what the handler keeps on the host.
        """
        return hashlib.sha256(f'{self._name}\0{handler}\0{self._storage_name}'.encode()).hexdigest()[:8]

    async def get_versions(self) -> list[BackupVersionModel]:
        await self._ensure_versions_cache()

        return self._versions

    async def get_completed_version(self) -> BackupVersionModel | None:
        incomplete = await self.get_incomplete_versions()
        complete = [version for version in await self.get_versions() if version not in incomplete]

        return complete[-1] if complete else None

    async def get_incomplete_versions(self) -> list[BackupVersionModel]:
        return []

    async def get_version(self, name: str) -> BackupVersionModel | None:
        await self._ensure_versions_cache()

        return next((version for version in self._versions if version.version == name), None)

    async def get_latest_version(self) -> BackupVersionModel | None:
        await self._ensure_versions_cache()

        return self._versions[-1] if self._versions else None

    async def resolve_version(self, name: str) -> BackupVersionModel:
        """
        The complete version given by latest, a date (YYYY-MM-DD) with a single version, or a version name.
        """
        incomplete = await self.get_incomplete_versions()
        complete = [version for version in await self.get_versions() if version not in incomplete]

        if name == 'latest':
            if not complete:
                raise UsBackupRuntimeError(f'Source "{self._name}" has no complete versions on this storage')

            return complete[-1]

        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', name):
            day = [version for version in complete if version.date.strftime('%Y-%m-%d') == name]

            # a day with several versions is never guessed, they can really differ
            if len(day) > 1:
                raise UsBackupRuntimeError(f'{name} has {len(day)} versions, pick one by name: {", ".join(version.version for version in day)}')

            if not day:
                before = [version.version for version in complete if version.date.strftime('%Y-%m-%d') < name][-1:]
                after = [version.version for version in complete if version.date.strftime('%Y-%m-%d') > name][:1]
                raise UsBackupRuntimeError(f'No version of "{self._name}" on {name}, the nearest are: {", ".join([*before, *after]) or "none"}')

            return day[0]

        version = await self.get_version(name)

        if not version:
            raise UsBackupRuntimeError(f'Version "{name}" of "{self._name}" not found. Use latest, a date (YYYY-MM-DD) or a name shown by "usbackup versions"')

        if version in incomplete:
            raise UsBackupRuntimeError(f'Version "{name}" is incomplete: it is still being written or was left by a crash')

        return version

    @property
    def lock_path(self) -> PathModel:
        return self._destination.join('backup.lock')

    async def acquire_lock(self, holder: str) -> bool:
        # exclusive creation makes checking and creating the lock a single atomic operation
        return await Fs.create_exclusive(self.lock_path, holder)

    async def get_lock_holder(self) -> str | None:
        return await Fs.read_text(self.lock_path)

    async def remove_lock_file(self, holder: str) -> None:
        # only the given holder's lock is removed, never one taken over by another process meanwhile
        await Fs.remove_if_content(self.lock_path, holder)

    async def prepare_destination(self) -> None:
        """
        Get the destination ready for a new version, under the source lock.
        """

    async def mark_complete(self) -> None:
        """
        Mark the newest version as complete, after it was written.
        """

    async def maintain(self) -> None:
        """
        Housekeeping after the retention policy removed versions.
        """

    @abstractmethod
    async def ensure_destination(self) -> None:
        """
        Make sure the source can be written to (and locked), before taking the lock.
        """

    @abstractmethod
    async def destination_exists(self) -> bool:
        pass

    @abstractmethod
    async def get_handlers(self, version: BackupVersionModel) -> list[str]:
        pass

    @abstractmethod
    async def version_contains(self, version: BackupVersionModel, path: str) -> bool:
        pass

    @abstractmethod
    async def entries(self, version: BackupVersionModel, handler: str, path: str) -> list[Entry]:
        """
        What path inside the handler folder of the version directly contains, or the file at path itself. Empty if path isn't there.
        """

    @abstractmethod
    async def restore(self, version: BackupVersionModel, handler: str, path: str, target: str) -> None:
        """
        Copy the handler folder of the version, or only path inside it, into the local folder target. With target -, the file at path goes to stdout.
        """

    @abstractmethod
    async def mount(self, version: BackupVersionModel, handler: str, mountpoint: str, cleanup: CleanupQueue) -> asyncio.Future:
        """
        Show the handler folder of the version read-only at mountpoint. Returns what to wait for while it stays mounted.
        """

    @abstractmethod
    async def new_version(self, version_date: datetime.datetime) -> BackupVersionModel:
        pass

    @abstractmethod
    async def write_version(self, version: BackupVersionModel, src: PathModel, previous: BackupVersionModel | None, *, bwlimit: int | None = None, snapshots: HandlerSnapshots | None = None) -> None:
        """
        Write a copy of the local version folder src as version, sharing unchanged data with previous where the format can,
        with the version's handler snapshots from snapshots.
        """

    @abstractmethod
    async def remove_version(self, version: BackupVersionModel) -> None:
        pass

    @abstractmethod
    async def verify(self, part: int, parts: int, *, bwlimit: int | None = None) -> None:
        """
        Read back the complete versions and check them against their checksums: all data, or the part-th of parts (from 1).
        Fails if any data doesn't match, bwlimit limits what is downloaded in KiB/s.
        """

    @abstractmethod
    async def _ensure_versions_cache(self) -> None:
        pass

    async def _check_storage_folder(self) -> None:
        # the storage folder (or bucket) itself is never created, so an unmounted disk fails the run instead of filling the system disk
        if not await Fs.exists(self._storage_path, 'd'):
            if not self._storage_path.has_folders:
                raise UsBackupRuntimeError(f'Bucket of storage "{self._storage_path}" does not exist. Create it once for a new storage')
            
            raise UsBackupRuntimeError(f'Storage folder "{self._storage_path}" does not exist (is the disk mounted?). Create it once by hand for a new storage')

    async def _bind(self, src: str, mountpoint: str, cleanup: CleanupQueue) -> None:
        # queued first, so the mount is removed on exit, and after a crash by the next start
        cleanup.push(f'unmount_{mountpoint}', 'unmount', path=mountpoint)

        try:
            # read-only, and nothing in a backup (e.g. setuid programs) can be run from it
            await CmdExec.exec(['mount', '--bind', '-o', 'ro,nosuid,nodev,noexec', src, mountpoint])
        except Exception:
            cleanup.pop(f'unmount_{mountpoint}')
            raise
