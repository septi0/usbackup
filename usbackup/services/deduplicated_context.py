import os
import asyncio
import logging
import datetime
from usbackup.libraries.cleanup_queue import CleanupQueue
from usbackup.libraries.fs import Fs, Entry
from usbackup.libraries.snapshot_repository import SnapshotRepository, SnapshotRepositoryError, RepositoryLockedError, Snapshot
from usbackup.libraries.snapshot_backends import open_repository
from usbackup.models.source import SourceModel
from usbackup.models.storage import StorageModel
from usbackup.models.version import BackupVersionModel
from usbackup.models.path import PathModel
from usbackup.services.context import ContextService
from usbackup.services.handler_snapshots import HandlerSnapshots
from usbackup.exceptions import UsBackupRuntimeError

__all__ = ['DeduplicatedContextService']

class DeduplicatedContextService(ContextService):
    """
    A source on a deduplicated storage: its versions are the snapshots in its own repository, in SOURCE/repositories/BACKEND/.
    """
    # the backend locks the repository itself while reading, so a prune can't remove a snapshot being restored
    read_lock: bool = False
    atomic_versions: bool = True
    _busy_message: str = 'Repository is busy (a job is pruning it), try again in a few minutes'

    def __init__(self, source: SourceModel, storage: StorageModel, *, logger: logging.Logger):
        super().__init__(source, storage, logger=logger)

        self._format: str = storage.format
        self._password: str = storage.encryption_password or ''
        self._repository: SnapshotRepository | None = None
        self._repository_exists: bool = False
        # listed when the repository is opened (none before the first replication), they become the versions
        self._listed_snapshots: list[Snapshot] = []
        self._snapshot_ids: dict[str, str] = {}
        # what restic ls showed, by snapshot id and path, a snapshot never changes
        self._listings: dict[tuple[str, str], list[Entry]] = {}
        # the deduplicated handlers' parts of the versions it copies, in the same repository
        self._snapshots: HandlerSnapshots = HandlerSnapshots(self._destination, self._password, source.name, logger=logger)

        # the repository can't hold our lock file, so the lock is kept on this server
        self._lock_path: PathModel = PathModel.model_validate(os.path.join(SnapshotRepository.lock_dir, storage.name, source.name, 'backup.lock'))

    @property
    def lock_path(self) -> PathModel:
        return self._lock_path

    async def acquire_lock(self, holder: str) -> bool:
        os.makedirs(os.path.dirname(self._lock_path.path), mode=0o700, exist_ok=True)

        return await super().acquire_lock(holder)

    async def get_handlers(self, version: BackupVersionModel) -> list[str]:
        handlers = [os.path.basename(entry.name) for entry in await self._ls(version, '') if entry.name and entry.name != self.checksums_file]

        return list(dict.fromkeys([*handlers, *await self._snapshots.handlers(version)]))

    async def version_contains(self, version: BackupVersionModel, path: str) -> bool:
        await self._open()
        handler, _, rest = path.partition('/')

        if handler in await self._snapshots.handlers(version):
            return await self._snapshots.contains(version, handler, rest)

        return bool(await self._ls(version, path))

    async def entries(self, version: BackupVersionModel, handler: str, path: str) -> list[Entry]:
        await self._open()

        if handler in await self._snapshots.handlers(version):
            return await self._snapshots.entries(version, handler, path)

        listed = os.path.join(handler, path).rstrip('/')
        found = await self._ls(version, listed)
        itself = next((entry for entry in found if entry.name == listed), None)

        if itself and itself.type != 'd':
            return [itself._replace(name=os.path.basename(listed))]

        return sorted(entry._replace(name=os.path.basename(entry.name)) for entry in found if os.path.dirname(entry.name) == listed)

    async def restore(self, version: BackupVersionModel, handler: str, path: str, target: str) -> None:
        repository = await self._open()

        try:
            if handler in await self._snapshots.handlers(version):
                await self._snapshots.restore(version, handler, path, target)
            elif target == '-':
                await repository.dump(self._snapshot_ids[version.version], os.path.join(handler, path), target, None)
            else:
                await repository.restore(self._snapshot_ids[version.version], handler, path, target)
        except RepositoryLockedError:
            raise UsBackupRuntimeError(self._busy_message)

    async def mount(self, version: BackupVersionModel, handler: str, mountpoint: str, cleanup: CleanupQueue) -> asyncio.Future:
        repository = await self._open()

        if handler in await self._snapshots.handlers(version):
            await self._snapshots.mount(handler)

        try:
            folder, mounted = await repository.mount(self._snapshot_ids[version.version], handler, mountpoint, cleanup)
        except RepositoryLockedError:
            raise UsBackupRuntimeError(self._busy_message)
        except SnapshotRepositoryError as e:
            raise UsBackupRuntimeError(str(e)) from e

        # only the handler folder of the version is shown, the same way as on a plain storage
        await self._bind(folder, mountpoint, cleanup)

        return mounted

    async def destination_exists(self) -> bool:
        await self._open()

        return self._repository_exists

    async def ensure_destination(self) -> None:
        await self._check_storage_folder()

    async def prepare_destination(self) -> None:
        repository = await self._open()

        if self._repository_exists:
            await self._snapshots.remove_orphans(await self.get_versions())
            return

        # the backend creates the folders below with the server's default mode, so the source folder keeps everyone else out
        if self._storage_path.has_folders:
            await Fs.mkdir(self._destination, '700')

        self._logger.info(f'Creating {repository.name} repository "{repository.location}"')
        await repository.init()

        self._repository_exists = True

    async def new_version(self, version_date: datetime.datetime) -> BackupVersionModel:
        # a snapshot only exists once it is saved, there is nothing to create before
        return BackupVersionModel(version_date.strftime(self._version_format), self._destination, version_date)

    async def write_version(self, version: BackupVersionModel, src: PathModel, previous: BackupVersionModel | None, *, bwlimit: int | None = None, snapshots: HandlerSnapshots | None = None) -> None:
        repository = await self._open()
        await self._ensure_versions_cache()

        # the handler snapshots first, the version only exists once its own snapshot is saved
        copied = await self._snapshots.copy(snapshots, version) if snapshots else []

        self._logger.info(f'Replicating "{src}" to {repository.name} repository "{repository.location}"')

        try:
            # the backend finds unchanged data itself, previous isn't needed
            summary = await repository.backup(src, version.date, bwlimit=bwlimit)
        except BaseException:
            # copies without their version are removed now, or after a crash by the next run (remove_orphans)
            try:
                await self._snapshots.remove(copied)
            except Exception as e:
                self._logger.warning(f'Copied handler snapshots of the failed version are removed by the next run. {e}')

            raise

        self._logger.info(summary)

        self._snapshot_ids[version.version] = summary.snapshot_id
        self._versions.append(version)

    async def remove_version(self, version: BackupVersionModel) -> None:
        repository = await self._open()
        await self._ensure_versions_cache()

        # the version's own snapshot and its handler snapshots go together, never a part alone
        snapshot_ids = [self._snapshot_ids[version.version], *[snapshot.id for snapshot in await self._snapshots.snapshots(version)]]
        self._snapshots.invalidate()

        try:
            await repository.forget(snapshot_ids)
        except RepositoryLockedError as e:
            # another job holds the repository, the snapshot is removed by the next run instead
            self._logger.warning(f'Repository is locked, snapshot "{version}" is kept until the next run. {e}')
            return

        self._versions.remove(version)
        self._logger.info(f'Removed snapshot "{version}"')

    async def maintain(self) -> None:
        repository = await self._open()

        # nothing to maintain before the first replication created the repository
        if not self._repository_exists:
            return

        await repository.maintain(self._logger)

    async def verify(self, part: int, parts: int, *, bwlimit: int | None = None) -> None:
        repository = await self._open()

        # the version snapshots and their handler snapshots are in the same repository, one check reads them all
        self._logger.info(f'Verifying {repository.name} repository "{repository.location}"')
        await repository.verify(part, parts, bwlimit=bwlimit)

    async def _open(self) -> SnapshotRepository:
        if not self._repository:
            self._repository, snapshots = await open_repository(self._format, self._destination, self._password, self._name)
            self._repository_exists = snapshots is not None
            self._listed_snapshots = snapshots or []

            # the handler snapshots of the versions are in the same repository, so they're listed already
            if snapshots is not None:
                self._snapshots.use(self._repository, snapshots)

        return self._repository

    async def _ls(self, version: BackupVersionModel, path: str) -> list[Entry]:
        key = (self._snapshot_ids[version.version], path)

        if key not in self._listings:
            self._listings[key] = await (await self._open()).ls(*key)

        return self._listings[key]

    async def _ensure_versions_cache(self) -> None:
        if self._cache_generated:
            return

        await self._open()
        versions = []

        # handler snapshots are parts of a version, not versions of their own
        for snapshot in [snapshot for snapshot in self._listed_snapshots if not snapshot.tag('handler')]:
            version = snapshot.date.strftime(self._version_format)

            self._snapshot_ids[version] = snapshot.id
            versions.append(BackupVersionModel(version, self._destination, snapshot.date))

        versions.sort(key=lambda x: x.date)

        self._cache_generated = True
        self._versions = versions
