import os
import shlex
import shutil
import asyncio
import logging
import datetime
from usbackup.libraries.cmd_exec import CmdExec
from usbackup.libraries.checksums import Checksums
from usbackup.libraries.cleanup_queue import CleanupQueue
from usbackup.libraries.fs import Fs, Entry
from usbackup.libraries.fs_transfer import FsTransfer
from usbackup.libraries.snapshot_repository import RepositoryLockedError
from usbackup.models.source import SourceModel
from usbackup.models.storage import StorageModel
from usbackup.models.version import BackupVersionModel
from usbackup.models.path import PathModel
from usbackup.models.handler_base import HandlerBaseModel
from usbackup.services.context import ContextService
from usbackup.services.handler_snapshots import HandlerSnapshots
from usbackup.services.version_writer import VersionWriter, PlainVersionWriter, DeduplicatedVersionWriter
from usbackup.exceptions import UsBackupRuntimeError

__all__ = ['PlainContextService']

class PlainContextService(ContextService):
    """
    A source on a plain storage: every version is a folder of files, unchanged ones hard-linked to the previous version.
    """
    def __init__(self, source: SourceModel, storage: StorageModel, *, logger: logging.Logger):
        super().__init__(source, storage, logger=logger)

        # versions are renamed with this prefix before removal, so an interrupted removal never looks like a version
        self._removed_version_prefix: str = 'deleting-'
        self._reported_problems: int = 100
        # plain versions are unencrypted, so the repository of the deduplicated handlers next to them has no password either
        self._snapshots: HandlerSnapshots = HandlerSnapshots(self._destination, None, source.name, logger=logger)

    async def get_completed_version(self) -> BackupVersionModel | None:
        await self._ensure_versions_cache()

        # the latest symlink only moves after a successful run, so it never points to a running or failed version
        target = await Fs.readlink(self._destination.join('latest'))

        return await self.get_version(target) if target else None

    async def get_incomplete_versions(self) -> list[BackupVersionModel]:
        completed = await self.get_completed_version()

        # latest only moves after a successful run, so a newer version is still being written or was left by a crash
        return [version for version in await self.get_versions() if not completed or version.date > completed.date]

    async def get_handlers(self, version: BackupVersionModel) -> list[str]:
        handlers = [name for name in await Fs.ls(version.path) if name != self.checksums_file]

        return list(dict.fromkeys([*handlers, *await self._snapshots.handlers(version)]))

    async def version_contains(self, version: BackupVersionModel, path: str) -> bool:
        handler, _, rest = path.partition('/')

        if handler in await self._snapshots.handlers(version):
            return await self._snapshots.contains(version, handler, rest)

        return await Fs.exists(version.path.join(path))

    async def entries(self, version: BackupVersionModel, handler: str, path: str) -> list[Entry]:
        if handler in await self._snapshots.handlers(version):
            return await self._snapshots.entries(version, handler, path)

        return await Fs.entries(version.path.join(os.path.join(handler, path)))

    async def restore(self, version: BackupVersionModel, handler: str, path: str, target: str) -> None:
        if handler in await self._snapshots.handlers(version):
            return await self._snapshots.restore(version, handler, path, target)

        if target == '-':
            src = version.path.join(os.path.join(handler, path))
            return await CmdExec.stream_to_file(['cat', '--', src.path], target, None, host=src.host)

        # the ./ marks where the kept part of the path starts, so path lands in target as it is inside the handler folder
        src = version.path.join(os.path.join(handler, '.', path))
        await FsTransfer.copy_tree(src, PathModel.model_validate(target), relative=True)

    async def mount(self, version: BackupVersionModel, handler: str, mountpoint: str, cleanup: CleanupQueue) -> asyncio.Future:
        if handler in await self._snapshots.handlers(version):
            await self._snapshots.mount(handler)

        if not self._storage_path.is_local:
            return await self._mount_remote(version.path.join(handler), mountpoint, cleanup)

        await self._bind(version.path.join(handler).path, mountpoint, cleanup)

        # nothing to wait for, the mount stays until the command is stopped
        return asyncio.get_running_loop().create_future()

    async def _mount_remote(self, src: PathModel, mountpoint: str, cleanup: CleanupQueue) -> asyncio.Future:
        if not shutil.which('sshfs'):
            raise UsBackupRuntimeError('Mounting a remote plain storage needs sshfs, install it')

        host = src.host
        cmd_prefix, ssh_opts = CmdExec.gen_ssh_opts(host)
        # read-only, and nothing in a backup (e.g. setuid programs) can be run from it
        options = f'ro,nosuid,nodev,noexec,ssh_command={shlex.join([*cmd_prefix, "ssh", *ssh_opts])}'

        # queued first, so the mount is removed on exit, and after a crash by the next start
        cleanup.push(f'unmount_{mountpoint}', 'unmount', path=mountpoint)

        # sshfs serves the mount until it is stopped
        mounted = asyncio.create_task(CmdExec.exec(['sshfs', '-f', '-o', options, f'{CmdExec.gen_ssh_remote(host)}:{src.path}', mountpoint], env=CmdExec.gen_ssh_env(host)))

        if not await Fs.wait_mounted(mountpoint, mounted):
            raise UsBackupRuntimeError('sshfs stopped before the version was mounted')

        return mounted

    async def new_version(self, version_date: datetime.datetime) -> BackupVersionModel:
        await self._ensure_versions_cache()

        version = version_date.strftime(self._version_format)
        version_path = self._destination.join(version)

        # never write into, or later remove on failure, a version that already exists (e.g. a second run within the same second)
        if await Fs.exists(version_path):
            raise UsBackupRuntimeError(f'Version "{version}" already exists')

        self._logger.info(f'Creating version directory {version_path}')
        await Fs.mkdir(version_path)

        version_model = BackupVersionModel(version, version_path, version_date)

        self._versions.append(version_model)

        return version_model

    def writer(self, version: BackupVersionModel, handler: HandlerBaseModel, previous: BackupVersionModel | None, *, logger: logging.Logger) -> VersionWriter:
        """
        The writer of the handler's part of version, in the handler's format, with previous for its unchanged data.
        """
        if handler.deduplicated:
            return DeduplicatedVersionWriter(self._snapshots, version, previous, self._host, handler.handler, self.handler_id(handler.handler), logger=logger)

        return PlainVersionWriter(version, previous, self._host, handler.handler, self.handler_id(handler.handler), logger=logger)

    async def write_checksums(self, version: BackupVersionModel, previous: BackupVersionModel | None) -> None:
        """
        Write the checksums of the version's files into it, taking those of previous for the files hard-linked to it.
        """
        # a file hard-linked to the previous version is the same file, so only new and changed files are read
        known = await self._checksums_by_inode(previous) if previous else {}
        files = await Fs.files(version.path)

        # a file hard-linked several times is read once
        unknown = {inode: name for name, inode in files.items() if inode not in known}
        known.update(zip(unknown, await Checksums.compute(version.path, list(unknown.values()))))
        unreadable = [name for inode, name in unknown.items() if known[inode] is None]

        if unreadable:
            raise UsBackupRuntimeError(f'{len(unreadable)} files can\'t be read, the first: "{unreadable[0]}"')

        path = version.path.join(self.checksums_file).path

        try:
            with open(path, 'w', encoding='utf-8', errors='surrogateescape') as file:
                file.writelines(Checksums.line(name, known[files[name]]) for name in sorted(files))
        except Exception:
            # a cut off list would report the files after the cut as missing, without one the version is only not verifiable
            if os.path.exists(path):
                os.remove(path)

            raise

        self._logger.info(f'Wrote the checksums of {len(files)} files, {len(unknown)} of them read')

    async def _checksums_by_inode(self, version: BackupVersionModel) -> dict[int, bytes]:
        """
        The checksums of the version's files by inode, none if it has no checksums.
        """
        checksums = await Fs.read_text(version.path.join(self.checksums_file), strip=False)

        if not checksums:
            return {}

        files = await Fs.files(version.path)

        return {files[name]: digest for name, digest in Checksums.parse(checksums) if name in files}

    async def write_version(self, version: BackupVersionModel, src: PathModel, previous: BackupVersionModel | None, *, bwlimit: int | None = None, snapshots: HandlerSnapshots | None = None) -> None:
        # the handler snapshots first, a failed version is removed with all of its parts
        if snapshots:
            await self._snapshots.copy(snapshots, version)

        if previous:
            self._logger.info(f'Using "{previous.path}" as link-dest for replication')

        # add trailing slash to source path to copy the contents of the directory instead of the directory itself
        src_trailing = src.model_copy()
        src_trailing.path = src.path.rstrip('/') + '/'

        self._logger.info(f'Replicating "{src}" to "{version.path}"')

        stats, _ = await FsTransfer.copy_tree(src_trailing, version.path, link_dest=previous.path if previous else None, bwlimit=bwlimit, reuse_ssh=True)
        self._logger.debug(stats)

    async def remove_version(self, version: BackupVersionModel) -> None:
        await self._ensure_versions_cache()

        try:
            await self._snapshots.remove(await self._snapshots.snapshots(version))
        except RepositoryLockedError as e:
            # a restore reads the repository, the whole version stays until the next run instead of losing a part
            self._logger.warning(f'Repository is locked, version "{version}" is kept until the next run. {e}')
            return

        if not await Fs.exists(version.path, 'd'):
            self._logger.warning(f'Version "{version}" does not exist')
            return

        self._versions.remove(version)

        # rename first so an interrupted removal never leaves a partial version behind
        await Fs.remove_atomically(version.path, self.get_removed_version_path(version))

        self._logger.info(f'Removed version path "{version.path}"')

    def get_removed_version_path(self, version: BackupVersionModel) -> PathModel:
        return self._destination.join(f'{self._removed_version_prefix}{version.version}')

    async def prepare_destination(self) -> None:
        for entry in await Fs.ls(self._destination):
            if not entry.startswith(self._removed_version_prefix):
                continue

            self._logger.warning(f'Purging interrupted version removal "{entry}"')
            await Fs.rm(self._destination.join(entry))

        await self._snapshots.remove_orphans(await self.get_versions())

    async def maintain(self) -> None:
        await self._snapshots.maintain()

    async def verify(self, part: int, parts: int, *, bwlimit: int | None = None) -> None:
        # the files are read where the storage is, only their checksums are sent
        incomplete = await self.get_incomplete_versions()
        read: set[int] = set()
        # the problem of each damaged file, so every version holding it reports it
        damaged: dict[int, str] = {}
        unverifiable = []
        problems = []

        for version in [version for version in await self.get_versions() if version not in incomplete]:
            version_problems = await self._verify_version(version, part, parts, read, damaged)

            if version_problems is None:
                unverifiable.append(version.version)
            else:
                problems += version_problems

        self._logger.info(f'Read {len(read)} files')

        if unverifiable:
            self._logger.warning(f'Versions without checksums can\'t be verified: {", ".join(unverifiable)}')

        # a damaged disk can break thousands of files, the report names the first ones
        for problem in problems[:self._reported_problems]:
            self._logger.error(problem)

        if len(problems) > self._reported_problems:
            self._logger.error(f'... and {len(problems) - self._reported_problems} more')

        # after the files are reported, so a failed check of the handler snapshots doesn't hide them
        await self._snapshots.verify(part, parts, bwlimit=bwlimit)

        if problems:
            raise UsBackupRuntimeError(f'{len(problems)} files are damaged or missing, the first: {problems[0]}')

    async def _verify_version(self, version: BackupVersionModel, part: int, parts: int, read: set[int], damaged: dict[int, str]) -> list[str] | None:
        """
        The problems of the version's files in the part, None if it has no checksums. The files in read are skipped, the ones read are added to it, and the damaged ones to damaged.
        """
        # a version of its own, so the list of its files is freed before the next one is read
        path = version.path.join(self.checksums_file)
        checksums = await Fs.read_text(path, strip=False)

        if checksums is None:
            # a version written before checksums existed has none, a list that is there but can't be read is damaged
            return [f'"{version}/{self.checksums_file}" can\'t be read'] if await Fs.exists(path) else None

        files = await Fs.files(version.path)
        problems = []
        batch = []

        for name, digest in Checksums.parse(checksums):
            inode = files.get(name)

            # a part holds the files by their checksum, and a file hard-linked several times, also into other versions, is read once
            if inode is None:
                problems.append(f'"{version}/{name}" is missing')
            elif inode in damaged:
                problems.append(f'"{version}/{name}" {damaged[inode]}')
            elif inode not in read and int.from_bytes(digest, 'big') % parts == part - 1:
                read.add(inode)
                batch.append((name, digest, inode))

            # read while the list is walked, so a large version never holds all the files to read
            if len(batch) == Checksums.batch_size:
                problems += await self._mismatches(version, batch, damaged)
                batch = []

        return problems + await self._mismatches(version, batch, damaged)

    async def _mismatches(self, version: BackupVersionModel, expected: list[tuple[str, bytes, int]], damaged: dict[int, str]) -> list[str]:
        """
        The problems of the version's files that can't be read or don't match their expected checksum, which are added to damaged by inode.
        """
        computed = await Checksums.compute(version.path, [name for name, _, _ in expected])
        problems = []

        for (name, digest, inode), actual in zip(expected, computed):
            if actual != digest:
                damaged[inode] = 'can\'t be read' if actual is None else 'does not match its checksum'
                problems.append(f'"{version}/{name}" {damaged[inode]}')

        return problems

    async def mark_complete(self) -> None:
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
            await self._check_storage_folder()

            self._logger.info(f'Creating context directory "{self._destination}"')
            # backups keep setuid files, devices and permissions of the source, so only root may enter them
            await Fs.mkdir(self._destination, '700')

    async def _ensure_versions_cache(self) -> None:
        if self._cache_generated:
            return

        versions = []

        for version in await Fs.ls(self._destination):
            try:
                version_date = datetime.datetime.strptime(version, self._version_format)
            except ValueError:
                continue

            version_path = self._destination.join(version)
            versions.append(BackupVersionModel(version, version_path, version_date))

        versions.sort(key=lambda x: x.date)

        self._cache_generated = True
        self._versions = versions
