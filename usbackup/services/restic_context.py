import os
import logging
import datetime
from usbackup.libraries.restic import Restic, ResticLockedError
from usbackup.models.source import SourceModel
from usbackup.models.storage import StorageModel
from usbackup.models.version import BackupVersionModel
from usbackup.models.path import PathModel
from usbackup.services.context import ContextService

__all__ = ['ResticContextService']

class ResticContextService(ContextService):
    """
    A source on a restic storage: versions are the snapshots tagged with the source name.
    """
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
