import os
import shutil
import hashlib
import asyncio
import logging
import datetime
from usbackup.libraries.cleanup_queue import CleanupQueue
from usbackup.libraries.restic import Restic, ResticLockedError
from usbackup.models.source import SourceModel
from usbackup.models.storage import StorageModel
from usbackup.models.version import BackupVersionModel
from usbackup.models.path import PathModel
from usbackup.services.context import ContextService
from usbackup.exceptions import UsBackupRuntimeError

__all__ = ['ResticContextService']

class ResticContextService(ContextService):
    """
    A source on a restic storage: versions are the snapshots tagged with the source name.
    """
    # restic locks the repository itself while reading, so a prune can't remove a snapshot being restored
    read_lock: bool = False
    _busy_message: str = 'Repository is busy (a job is pruning it), try again in a few minutes'

    def __init__(self, source: SourceModel, storage: StorageModel, *, restic: Restic, logger: logging.Logger):
        super().__init__(source, storage, logger=logger)

        # the repository holds all sources, the snapshots of a source are found by its tag
        self._destination = storage.path
        self._restic: Restic = restic
        self._snapshot_ids: dict[str, str] = {}

        # the repository can't hold our lock file, so the lock is kept on this server
        self._lock_path: PathModel = PathModel.model_validate(os.path.join(Restic.lock_dir, storage.name, source.name, 'backup.lock'))

    @property
    def restic(self) -> Restic:
        return self._restic

    @property
    def lock_path(self) -> PathModel:
        return self._lock_path

    async def acquire_lock(self, holder: str) -> bool:
        os.makedirs(os.path.dirname(self._lock_path.path), mode=0o700, exist_ok=True)

        return await super().acquire_lock(holder)

    async def get_incomplete_versions(self) -> list[BackupVersionModel]:
        # a snapshot only exists once it is complete
        return []

    async def get_handlers(self, version: BackupVersionModel) -> list[str]:
        root = self._snapshot_path()

        return [os.path.basename(path) for path in await self._restic.ls(self._snapshot_ids[version.version], root) if path != root]

    async def version_contains(self, version: BackupVersionModel, path: str) -> bool:
        return bool(await self._restic.ls(self._snapshot_ids[version.version], self._snapshot_path(path)))

    async def restore(self, version: BackupVersionModel, handler: str, path: str, target: str) -> None:
        try:
            await self._restic.restore(self._snapshot_ids[version.version], self._snapshot_path(handler), path, target)
        except ResticLockedError:
            raise UsBackupRuntimeError(self._busy_message)

    async def mount(self, version: BackupVersionModel, handler: str, mountpoint: str, cleanup: CleanupQueue) -> asyncio.Future:
        # restic calls fusermount, which the fuse3 package of most distributions links to fusermount3
        if not shutil.which('fusermount'):
            raise UsBackupRuntimeError('Mounting a restic storage needs fusermount, install fuse3')

        # the repository is mounted privately, only the handler folder of the version is shown at mountpoint, and a mount point holds one mount at a time
        repository_dir = os.path.join(Restic.mount_dir, 'mount', hashlib.sha1(mountpoint.encode()).hexdigest()[:16])
        os.makedirs(repository_dir, mode=0o700, exist_ok=True)

        mounted = asyncio.create_task(self._restic.mount(repository_dir))

        # restic takes a moment to open the repository, and stops at once on a problem like a wrong password
        while not os.path.ismount(repository_dir):
            if mounted.done():
                try:
                    await mounted
                except ResticLockedError:
                    raise UsBackupRuntimeError(self._busy_message)

                raise UsBackupRuntimeError('restic mount stopped before the repository was mounted')

            await asyncio.sleep(0.5)

        cleanup.push(f'unmount_{repository_dir}', 'unmount', path=repository_dir)

        snapshot_id = self._snapshot_ids[version.version]
        await self._bind(os.path.join(repository_dir, 'ids', snapshot_id[:8], self._snapshot_path(handler).lstrip('/')), mountpoint, cleanup)

        # restic serves the mount until the command is stopped
        return mounted

    def _snapshot_path(self, path: str = '') -> str:
        # every snapshot of a source holds its version under the same root
        return os.path.join(self._restic.snapshot_root(self._name), path).rstrip('/')

    async def destination_exists(self) -> bool:
        return await self._restic.exists()

    async def remove_version(self, version: BackupVersionModel) -> None:
        await self._ensure_versions_cache()

        try:
            await self._restic.forget(self._snapshot_ids[version.version])
        except ResticLockedError as e:
            # another job holds the repository, the snapshot is removed by the next run instead
            self._logger.warning(f'Repository is locked, snapshot "{version}" is kept until the next run. {e}')
            return

        self._versions.remove(version)
        self._logger.info(f'Removed snapshot "{version}"')

    async def _ensure_versions_cache(self) -> None:
        if self._cache_generated:
            return

        versions = []

        for snapshot in await self._restic.snapshots(self._name):
            # local time like 2026-11-27T05:00:01.123+02:00, versions are named to the second
            date = datetime.datetime.fromisoformat(snapshot['time'][:19])
            version = date.strftime(self._version_format)

            self._snapshot_ids[version] = snapshot['id']
            versions.append(BackupVersionModel(version, self._destination, date))

        versions.sort(key=lambda x: x.date)

        self._cache_generated = True
        self._versions = versions
