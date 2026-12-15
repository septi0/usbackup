import os
import logging
from usbackup.libraries.snapshot_repository import SnapshotRepository, Snapshot, BackupSummary
from usbackup.libraries.snapshot_backends import backends, open_repository
from usbackup.libraries.stream_transform import StreamTransform
from usbackup.libraries.fs import Fs, Entry
from usbackup.models.host import HostModel
from usbackup.models.path import PathModel
from usbackup.models.version import BackupVersionModel
from usbackup.handlers import dynamic_loader
from usbackup.exceptions import UsBackupRuntimeError

__all__ = ['HandlerSnapshots']

class HandlerSnapshots:
    """
    The parts of a source's versions kept by handlers with "format: deduplicated": one snapshot per file in the source's repository,
    dated like its version and tagged with its handler. A version owns the snapshots of its date, they're written, copied and removed with it.
    """
    def __init__(self, container: PathModel, password: str | None, source: str, *, logger: logging.Logger) -> None:
        self._container: PathModel = container
        self._password: str | None = password
        self._source: str = source
        self._logger: logging.Logger = logger

        self._repository: SnapshotRepository | None = None
        self._exists: bool = False
        # all snapshots of the repository, listed once and again only after this class changed them
        self._listed: list[Snapshot] | None = None

    def use(self, repository: SnapshotRepository, snapshots: list[Snapshot]) -> None:
        """
        Use a repository that is already open with its snapshots, when the version is kept in the same one.
        """
        self._repository, self._exists, self._listed = repository, True, snapshots

    def invalidate(self) -> None:
        """
        List the snapshots again on the next read, after they changed.
        """
        self._listed = None

    async def handlers(self, version: BackupVersionModel) -> list[str]:
        return list(dict.fromkeys(snapshot.tag('handler') for snapshot in await self.snapshots(version)))

    async def snapshots(self, version: BackupVersionModel | None = None, handler: str | None = None) -> list[Snapshot]:
        """
        The handler snapshots, of one version and one handler when given.
        """
        if not await self._found():
            return []

        if self._listed is None:
            self._listed = await self._repository.snapshots()

        snapshots = [snapshot for snapshot in self._listed if snapshot.tag('handler')]

        return [snapshot for snapshot in snapshots if (not version or snapshot.date == version.date.replace(microsecond=0)) and (not handler or snapshot.tag('handler') == handler)]

    async def contains(self, version: BackupVersionModel, handler: str, path: str) -> bool:
        return bool(await self._files(version, handler, path))

    async def entries(self, version: BackupVersionModel, handler: str, path: str) -> list[Entry]:
        return sorted(Entry(os.path.basename(snapshot.paths[0]), 'f', snapshot.size or 0) for snapshot in await self._files(version, handler, path))

    async def write(self, version: BackupVersionModel, handler: str, cmd: list, host: HostModel, name: str, transform: str | None, *, ok_codes: tuple[int, ...] = ()) -> tuple[BackupSummary, str]:
        repository = await self._open()

        if not self._exists:
            self._logger.info(f'Creating {repository.name} repository "{repository.location}"')
            await repository.init()
            self._exists = True

        # the transform's name is kept with the snapshot, so restore knows what to undo
        tags = [f'handler={handler}', *([f'transform={transform}'] if transform else [])]
        self.invalidate()

        return await repository.backup_stream(cmd, host, name, version.date, tags, self._transform(handler, transform) if transform else None, ok_codes=ok_codes)

    async def restore(self, version: BackupVersionModel, handler: str, path: str, target: str) -> None:
        repository = await self._open()

        for snapshot in await self._files(version, handler, path):
            transform = snapshot.tag('transform')
            await repository.dump(snapshot.id, snapshot.paths[0], target if target == '-' else os.path.join(target, os.path.basename(snapshot.paths[0])), self._transform(handler, transform, reverse=True) if transform else None)

    async def mount(self, handler: str) -> None:
        # a mount shows a version as restore writes it, files kept transformed would look broken there
        raise UsBackupRuntimeError(f'"mount" isn\'t available for "{handler}" with "format: deduplicated", use "restore"')

    async def copy(self, source: 'HandlerSnapshots', version: BackupVersionModel) -> list[Snapshot]:
        """
        Copy the version's snapshots from source into this repository. Returns the copied snapshots.
        """
        snapshots = await source.snapshots(version)

        if not snapshots:
            return []

        repository = await self._open()

        if not self._exists:
            self._logger.info(f'Creating {repository.name} repository "{repository.location}"')
            await repository.init()
            self._exists = True

        self._logger.info(f'Copying {len(snapshots)} handler snapshots of version "{version}"')
        self.invalidate()
        await repository.copy(await source._open(), [snapshot.id for snapshot in snapshots])

        return await self.snapshots(version)

    async def remove(self, snapshots: list[Snapshot]) -> None:
        if not snapshots:
            return

        repository = await self._open()
        self.invalidate()
        # one call, so the snapshots of a version are removed together or not at all
        await repository.forget([snapshot.id for snapshot in snapshots])

    async def remove_orphans(self, versions: list[BackupVersionModel]) -> None:
        """
        Remove snapshots whose version is gone, left by a crash between writing them and removing their failed version.
        """
        dates = {version.date.replace(microsecond=0) for version in versions}
        orphans = [snapshot for snapshot in await self.snapshots() if snapshot.date not in dates]

        if orphans:
            self._logger.warning(f'Removing {len(orphans)} handler snapshots without a version, left by an interrupted run')
            await self.remove(orphans)

    async def maintain(self) -> None:
        if not await self._found():
            return

        await self._repository.maintain(self._logger, ' of the handler snapshots')

    async def verify(self, part: int, parts: int, *, bwlimit: int | None = None) -> None:
        if not await self._found():
            return

        self._logger.info(f'Verifying the {self._repository.name} repository of the handler snapshots')
        await self._repository.verify(part, parts, bwlimit=bwlimit)

    def _transform(self, handler: str, name: str, *, reverse: bool = False) -> StreamTransform:
        # the handler declares the transforms it uses, so the core never knows them
        transform = dynamic_loader('backup', handler).transforms.get(name)

        if not transform:
            raise UsBackupRuntimeError(f'Handler "{handler}" has no transform "{name}"')

        return transform(reverse=reverse)

    async def _files(self, version: BackupVersionModel, handler: str, path: str) -> list[Snapshot]:
        # each snapshot holds one file, an empty path means all of them
        return [snapshot for snapshot in await self.snapshots(version, handler) if not path or snapshot.paths[0].lstrip('/') == path.strip('/')]

    async def _found(self) -> bool:
        # without a repositories folder no deduplicated handler wrote here, and the backend's tool isn't needed
        if not self._repository and self._container.has_folders and not await Fs.exists(self._container.join('repositories'), 'd'):
            return False

        await self._open()

        return self._exists

    async def _open(self) -> SnapshotRepository:
        if not self._repository:
            for backend in backends['deduplicated']:
                backend.check_requirements()

            self._repository, self._listed = await open_repository('deduplicated', self._container, self._password, self._source)
            self._exists = self._listed is not None

        return self._repository
