import os
import re
import asyncio
import logging
import datetime
from usbackup.libraries.cmd_exec import CmdExec
from usbackup.libraries.cleanup_queue import CleanupQueue
from usbackup.libraries.fs import Fs
from usbackup.libraries.fs_transfer import FsTransfer
from usbackup.models.source import SourceModel
from usbackup.models.storage import StorageModel
from usbackup.models.host import HostModel
from usbackup.models.handler_base import HandlerBaseModel
from usbackup.models.version import BackupVersionModel
from usbackup.models.path import PathModel
from usbackup.exceptions import UsBackupRuntimeError

__all__ = ['ContextService']

class ContextService:
    # a restore takes the source lock, so the version it reads can't be pruned meanwhile
    read_lock: bool = True
    
    def __init__(self, source: SourceModel, storage: StorageModel, *, logger: logging.Logger):
        self._logger: logging.Logger = logger
        
        self._name: str = source.name
        self._host: HostModel = source.host
        self._handlers: list[HandlerBaseModel] = source.handlers
        self._storage_path: PathModel = storage.path
        self._destination: PathModel = storage.path.join(source.name)
        self._version_format: str = '%Y_%m_%d-%H_%M_%S'
        # versions are renamed with this prefix before removal, so an interrupted removal never looks like a version
        self._removed_version_prefix: str = 'deleting-'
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
        
    async def get_versions(self) -> list[BackupVersionModel]:
        await self._ensure_versions_cache()
        
        return self._versions
    
    async def get_completed_version(self) -> BackupVersionModel | None:
        await self._ensure_versions_cache()
        
        # the latest symlink only moves after a successful run, so it never points to a running or failed version
        target = await Fs.readlink(self._destination.join('latest'))
        
        return await self.get_version(target) if target else None
    
    async def get_incomplete_versions(self) -> list[BackupVersionModel]:
        completed = await self.get_completed_version()
        
        # latest only moves after a successful run, so a newer version is still being written or was left by a crash
        return [version for version in await self.get_versions() if not completed or version.date > completed.date]
    
    async def get_version(self, name: str) -> BackupVersionModel | None:
        await self._ensure_versions_cache()
        
        return next((version for version in self._versions if version.version == name), None)
    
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
    
    async def get_handlers(self, version: BackupVersionModel) -> list[str]:
        return await Fs.ls(version.path)
    
    async def version_contains(self, version: BackupVersionModel, path: str) -> bool:
        return await Fs.exists(version.path.join(path))
    
    async def restore(self, version: BackupVersionModel, handler: str, path: str, target: str) -> None:
        """
        Copy the handler folder of the version, or only path inside it, into the local folder target.
        """
        # the ./ marks where the kept part of the path starts, so path lands in target as it is inside the handler folder
        src = version.path.join(os.path.join(handler, '.', path))
        await FsTransfer.rsync(src, PathModel.model_validate(target), options=[*FsTransfer.preserve_options, 'relative'])
    
    async def mount(self, version: BackupVersionModel, handler: str, mountpoint: str, cleanup: CleanupQueue) -> asyncio.Future:
        """
        Show the handler folder of the version read-only at mountpoint. Returns what to wait for while it stays mounted.
        """
        if self._storage_path.protocol != 'local_fs':
            raise UsBackupRuntimeError('Mount needs a storage on this server, use restore for a remote one')
        
        await self._bind(version.path.join(handler).path, mountpoint, cleanup)
        
        # nothing to wait for, the mount stays until the command is stopped
        return asyncio.get_running_loop().create_future()
    
    async def _bind(self, src: str, mountpoint: str, cleanup: CleanupQueue) -> None:
        # queued first, so the mount is removed on exit, and after a crash by the next start
        cleanup.push(f'unmount_{mountpoint}', 'unmount', path=mountpoint)
        
        try:
            # read-only, and nothing in a backup (e.g. setuid programs) can be run from it
            await CmdExec.exec(['mount', '--bind', '-o', 'ro,nosuid,nodev,noexec', src, mountpoint])
        except Exception:
            cleanup.pop(f'unmount_{mountpoint}')
            raise
    
    async def get_latest_version(self) -> BackupVersionModel | None:
        await self._ensure_versions_cache()
        
        if not self._versions:
            return None
        
        # get the latest version
        return self._versions[-1]
    
    async def generate_version(self, version_date: datetime.datetime | None = None) -> BackupVersionModel:
        await self._ensure_versions_cache()
        
        version_date = version_date or datetime.datetime.now()
        version = version_date.strftime(self._version_format)
        version_path = self._destination.join(version)
        
        # never write into, or later remove on failure, a version that already exists (e.g. a second run within the same second)
        if await Fs.exists(version_path):
            raise UsBackupRuntimeError(f'Version "{version}" already exists')
        
        # create backup directory
        self._logger.info(f'Creating version directory {version_path}')
        await Fs.mkdir(version_path)
            
        version_model = BackupVersionModel(version, version_path, version_date)
        
        self._versions.append(version_model)
        
        return version_model
    
    async def remove_version(self, version: BackupVersionModel) -> None:
        await self._ensure_versions_cache()
        
        if not await Fs.exists(version.path, 'd'):
            self._logger.warning(f'Version "{version}" does not exist')
            return
        
        self._versions.remove(version)
        
        # rename first so an interrupted removal never leaves a partial version behind
        await Fs.remove_atomically(version.path, self.get_removed_version_path(version))
        
        self._logger.info(f'Removed version path "{version.path}"')
        
    def get_removed_version_path(self, version: BackupVersionModel) -> PathModel:
        return self._destination.join(f'{self._removed_version_prefix}{version.version}')

    async def purge_removed_versions(self) -> None:
        for entry in await Fs.ls(self._destination):
            if not entry.startswith(self._removed_version_prefix):
                continue

            self._logger.warning(f'Purging interrupted version removal "{entry}"')
            await Fs.rm(self._destination.join(entry))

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
        
    async def update_latest_symlink(self) -> None:
        latest_version = await self.get_latest_version()
        latest_link = self._destination.join('latest')

        if latest_version:
            self._logger.info(f'Updating "latest" symlink to "{latest_version.version}"')
            await Fs.symlink(latest_link, latest_version.version)
        else:
            if await Fs.exists(latest_link):
                await Fs.rm(latest_link)

    async def destination_exists(self) -> bool:
        return await Fs.exists(self._destination, 'd')

    async def ensure_destination(self) -> None:
        if not await Fs.exists(self._destination, 'd'):
            # the storage folder itself is never created, so an unmounted disk fails the run instead of filling the system disk
            if not await Fs.exists(self._storage_path, 'd'):
                raise UsBackupRuntimeError(f'Storage folder "{self._storage_path}" does not exist (is the disk mounted?). Create it once by hand for a new storage')
            
            self._logger.info(f'Creating context directory "{self._destination}"')
            # backups keep setuid files, devices and permissions of the source, so only root may enter them
            await Fs.mkdir(self._destination, '700')
        
    async def _ensure_versions_cache(self) -> None:
        if self._cache_generated:
            return
        
        versions = []
        
        # get all backup directories
        for version in await Fs.ls(self._destination):
            try:
                version_date = datetime.datetime.strptime(version, self._version_format)
            except ValueError:
                continue
            
            version_path = self._destination.join(version)
            versions.append(BackupVersionModel(version, version_path, version_date))
            
        if not versions:
            self._cache_generated = True
            self._versions = []
            return
        
        # sort the directories by date asc
        versions.sort(key=lambda x: x.date)
        
        self._cache_generated = True
        self._versions = versions