import logging
from usbackup.libraries.fs import Fs
from usbackup.libraries.snapshot_repository import SnapshotRepositoryError
from usbackup.libraries.snapshot_backends import backends
from usbackup.models.source import SourceModel
from usbackup.models.storage import StorageModel
from usbackup.services.context import ContextService
from usbackup.services.context_factory import context_factory
from usbackup.exceptions import UsBackupRuntimeError

__all__ = ['StorageService']

class StorageService:
    """
    What a storage holds, whatever its format: its sources and their versions.
    """
    def __init__(self, storage: StorageModel, sources: list[SourceModel], *, logger: logging.Logger):
        self._storage: StorageModel = storage
        self._sources: dict[str, SourceModel] = {source.name: source for source in sources}
        self._logger: logging.Logger = logger

    def is_configured(self, name: str) -> bool:
        return name in self._sources

    def context(self, name: str) -> ContextService:
        # a source removed from the config is still found on the storage by its name alone
        source = self._sources.get(name) or SourceModel(name=name, host='localhost', handlers=[])

        return context_factory(source, self._storage, logger=self._logger)

    async def ensure_available(self) -> None:
        # the tool check of a run isn't done here, an unrelated missing tool must never block a restore
        for backend in backends.get(self._storage.format, []):
            try:
                backend.check_requirements()
            except SnapshotRepositoryError as e:
                raise UsBackupRuntimeError(str(e))

        # without folders there is nothing to check, a missing bucket fails when a source's repository is opened
        if not self._storage.path.has_folders:
            return

        # an unmounted disk must never look like a storage without versions
        if not await Fs.exists(self._storage.path, 'd'):
            raise UsBackupRuntimeError(f'Storage "{self._storage.name}" is not available: "{self._storage.path}" not found (is the disk mounted?)')

    async def get_source_names(self) -> list[str]:
        # s3 can't be listed without a tool of its own, so only configured sources are found there
        found = await Fs.ls(self._storage.path) if self._storage.path.has_folders else []

        unknown = [name for name in dict.fromkeys(found) if name not in self._sources]

        # an unknown folder only counts as a source if it holds versions, so other folders on the disk are left out
        return [*self._sources, *[name for name in unknown if await self.context(name).get_versions()]]

    async def get_versions(self, name: str) -> list[dict]:
        context = self.context(name)
        versions = await context.get_versions()
        incomplete = await context.get_incomplete_versions()

        # a run holding the lock is still writing its version, otherwise it was left by a crash and the next run removes it
        state = 'in progress' if incomplete and await context.get_lock_holder() else 'incomplete'

        return [{'version': version.version, 'date': version.date, 'state': state if version in incomplete else 'complete'} for version in versions]
