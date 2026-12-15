import os
import re
import json
import shlex
import shutil
import asyncio
import hashlib
import datetime
import subprocess
from usbackup.libraries.cmd_exec import CmdExec, CmdExecProcessError
from usbackup.libraries.cleanup_queue import CleanupQueue
from usbackup.libraries.fs import Fs, Entry
from usbackup.libraries.stream_transform import StreamTransform
from usbackup.libraries.snapshot_repository import SnapshotRepository, SnapshotRepositoryError, RepositoryLockedError, RepositoryMissingError, Snapshot, BackupSummary
from usbackup.models.path import PathModel
from usbackup.models.host import HostModel

__all__ = ['Restic']

class Restic(SnapshotRepository):
    name: str = 'restic'
    # versions are bind-mounted for every backup, see backup()
    needs_root: bool = True
    # the "repository does not exist" exit code (10) appeared in 0.17
    min_version: tuple[int, int] = (0, 17)
    # older versions hang instead of exiting when saving fails, e.g. on a full storage
    recommended_version: tuple[int, int] = (0, 20)
    _repository_missing: int = 10
    _repository_locked: int = 11
    # a backup that saved its snapshot without some of the source data
    _backup_incomplete: int = 3

    @classmethod
    def required_tools(cls) -> list[str]:
        # versions are mounted at a fixed path in a private mount namespace, see backup()
        return ['restic', 'unshare', 'mount']

    @classmethod
    def check_requirements(cls) -> str | None:
        """
        Fail if restic is missing or older than min_version, warn if it's older than recommended_version.
        """
        if not shutil.which('restic'):
            raise SnapshotRepositoryError('restic is not installed')

        output = subprocess.run(['restic', 'version'], capture_output=True, text=True).stdout
        match = re.match(r'restic (\d+)\.(\d+)', output)

        if not match:
            raise SnapshotRepositoryError(f'Could not read the restic version from "{output.strip()}"')

        version = (int(match.group(1)), int(match.group(2)))

        if version < cls.min_version:
            raise SnapshotRepositoryError(f'restic {version[0]}.{version[1]} is too old, at least {cls.min_version[0]}.{cls.min_version[1]} is needed')

        if version < cls.recommended_version:
            return f'restic {version[0]}.{version[1]} works, {cls.recommended_version[0]}.{cls.recommended_version[1]} or newer is recommended: older versions can hang when the storage is full'

        return None

    async def init(self) -> None:
        await self._exec(['init'])

    async def snapshots(self) -> list[Snapshot]:
        # listing never takes a lock, so it neither waits for nor disturbs a prune of the repository
        output = await self._exec(['snapshots', '--json', '--no-lock', '--tag', self._source])

        # local time like 2026-11-27T05:00:01.123+02:00, versions are named to the second
        return [Snapshot(snapshot['id'], datetime.datetime.fromisoformat(snapshot['time'][:19]), tags=snapshot.get('tags'), paths=snapshot.get('paths'), size=snapshot.get('summary', {}).get('total_bytes_processed')) for snapshot in json.loads(output or '[]')]

    async def backup(self, src: PathModel, date: datetime.datetime, *, bwlimit: int | None = None) -> BackupSummary:
        mount_point = self._snapshot_path()
        os.makedirs(mount_point, mode=0o700, exist_ok=True)

        # hard-linked versions change every file's ctime, so only content changes count, and the snapshot is dated like the version it copies
        # --quiet leaves only the summary on stdout, the progress lines are never read
        backup = ['backup', '--json', '--quiet', '--ignore-ctime', '--tag', self._source, '--time', date.strftime('%Y-%m-%d %H:%M:%S'), *(['--limit-upload', str(bwlimit)] if bwlimit else []), mount_point]
        # the bind mount only exists in a private mount namespace, which disappears with the process
        mount = ['unshare', '--mount', '--propagation', 'private', 'sh', '-c', 'mount --bind "$1" "$2" && shift 2 && exec "$@"', 'sh', src.path, mount_point]

        try:
            output = await self._run(backup, prefix=mount)
        except CmdExecProcessError as e:
            if e.code == self._backup_incomplete:
                await self._forget_incomplete(date, e)

            raise self._error(e) from e

        return self._summary(output)

    async def backup_stream(self, cmd: list, host: HostModel, name: str, date: datetime.datetime, tags: list[str], transform: StreamTransform | None, *, ok_codes: tuple[int, ...] = ()) -> tuple[BackupSummary, str]:
        backup = ['backup', '--json', '--quiet', '--stdin', '--stdin-filename', name, '--tag', self._source, *[option for tag in tags for option in ('--tag', tag)], '--time', date.strftime('%Y-%m-%d %H:%M:%S')]

        # restic saves its input on end of file, so it's only closed once the whole stream arrived, otherwise restic is stopped and saves nothing
        output, warning = await CmdExec.pipe_through(cmd, ['restic', *self._gen_options(), *backup], transform, src_host=host, dst_env=self._gen_env(), src_ok_codes=ok_codes)

        return self._summary(output), warning

    async def dump(self, snapshot_id: str, path: str, target: str, transform: StreamTransform | None) -> None:
        # a stream snapshot holds its file at the root, a version under the snapshot path
        path = path if os.path.isabs(path) else self._snapshot_path(path)

        try:
            # quiet, restic prints some messages (e.g. waiting for a lock) to stdout, where they would mix with the file
            await CmdExec.stream_to_file(['restic', *self._gen_options(), 'dump', '--quiet', snapshot_id, path], target, transform, env=self._gen_env())
        except CmdExecProcessError as e:
            raise self._error(e) from e

    async def copy(self, source: SnapshotRepository, snapshot_ids: list[str]) -> None:
        if not isinstance(source, Restic) or not source.location.is_local:
            raise SnapshotRepositoryError(f'Snapshots are only copied from a local {self.name} repository')

        # the source's own key opens it, the copies are encrypted again with the key of this repository
        env = {'RESTIC_FROM_REPOSITORY': source.location.path}

        if source._password is None:
            options = ['--from-insecure-no-password']
        else:
            options = []
            env['RESTIC_FROM_PASSWORD'] = source._password

        try:
            await self._run(['copy', *options, *snapshot_ids], env=env)
        except CmdExecProcessError as e:
            raise self._error(e) from e

    async def ls(self, snapshot_id: str, path: str) -> list[Entry]:
        root = self._snapshot_path()
        output = await self._exec(['ls', '--json', '--no-lock', snapshot_id, self._snapshot_path(path)])
        nodes = [json.loads(line) for line in output.splitlines() if line.startswith('{')]
        types = {'file': 'f', 'dir': 'd', 'symlink': 'l'}

        entries = [(os.path.relpath(node['path'], root), types.get(node.get('type'), '?'), node.get('size', 0)) for node in nodes if node.get('struct_type') == 'node']

        return [Entry('' if name == '.' else name, kind, size) for name, kind, size in entries]

    async def restore(self, snapshot_id: str, path: str, include: str, target: str) -> None:
        # include is a pattern, so the characters of a pattern in a file name have to be escaped
        pattern = re.sub(r'([\[\]*?\\])', r'\\\1', include)

        await self._exec(['restore', f'{snapshot_id}:{self._snapshot_path(path)}', '--target', target, '--sparse', *(['--include', f'/{pattern}'] if include else [])])

    async def mount(self, snapshot_id: str, path: str, mountpoint: str, cleanup: CleanupQueue) -> tuple[str, asyncio.Future]:
        # restic calls fusermount, which the fuse3 package of most distributions links to fusermount3
        if not shutil.which('fusermount'):
            raise SnapshotRepositoryError('Mounting a restic storage needs fusermount, install fuse3')

        # the repository is mounted privately, and a mount point holds one mount at a time
        repository_dir = os.path.join(self._mount_dir(), 'mount', hashlib.sha1(mountpoint.encode()).hexdigest()[:16])
        os.makedirs(repository_dir, mode=0o700, exist_ok=True)

        # restic serves the mount until the command is stopped
        mounted = asyncio.create_task(self._exec(['mount', repository_dir]))

        # restic takes a moment to open the repository, and stops at once on a problem like a wrong password
        if not await Fs.wait_mounted(repository_dir, mounted):
            raise SnapshotRepositoryError('restic mount stopped before the repository was mounted')

        cleanup.push(f'unmount_{repository_dir}', 'unmount', path=repository_dir)

        return os.path.join(repository_dir, 'ids', snapshot_id[:8], self._snapshot_path(path).lstrip('/')), mounted

    async def forget(self, snapshot_ids: list[str]) -> None:
        await self._exec_exclusive(['forget', *snapshot_ids])

    async def prune(self) -> None:
        await self._exec_exclusive(['prune'])

    async def check(self) -> None:
        # the cache holds the metadata already, without it every check downloads all of it again
        await self._exec_exclusive(['check', '--with-cache'])

    async def verify(self, part: int, parts: int, *, bwlimit: int | None = None) -> None:
        # never with the cache, restic would read the cached metadata packs instead of the stored ones
        data = '--read-data' if parts == 1 else f'--read-data-subset={part}/{parts}'

        # no lock, so a restore or mount can read the repository during a long check, the caller's source lock keeps backups and prunes out
        await self._exec(['check', '--no-lock', data, *(['--limit-download', str(bwlimit)] if bwlimit else [])])

    def _mount_dir(self) -> str:
        return os.path.join(self.run_dir, 'restic')

    def _snapshot_path(self, path: str = '') -> str:
        # every snapshot of a source holds its version under the same root, which must never change (restic matches files by path)
        return os.path.join(self._mount_dir(), self._source, path).rstrip('/')

    async def _exec(self, args: list, *, prefix: list = []) -> str:
        try:
            return await self._run(args, prefix=prefix)
        except CmdExecProcessError as e:
            raise self._error(e) from e

    async def _forget_incomplete(self, date: datetime.datetime, error: CmdExecProcessError) -> None:
        # a version is saved completely or not at all, the next run copies it again
        try:
            for snapshot in await self.snapshots():
                if snapshot.date == date.replace(microsecond=0) and not snapshot.tag('handler'):
                    await self.forget([snapshot.id])
        except SnapshotRepositoryError as e:
            raise SnapshotRepositoryError(f'{error}\nThe incomplete snapshot dated {date:%Y-%m-%d %H:%M:%S} could not be removed and counts as replicated until it is forgotten: {e}') from error

    async def _exec_exclusive(self, args: list) -> str:
        try:
            return await self._exec(args)
        except RepositoryLockedError:
            # a crashed run leaves its lock behind, unlock only removes locks of dead processes on this server and old ones
            await self._exec(['unlock'])

            return await self._exec(args)

    async def _run(self, args: list, *, prefix: list = [], env: dict | None = None) -> str:
        return await CmdExec.exec([*prefix, 'restic', *self._gen_options(), *args], env={**self._gen_env(), **(env or {})})

    def _summary(self, output: str) -> BackupSummary:
        messages = [json.loads(line) for line in output.splitlines() if line.startswith('{')]
        summary = next((message for message in messages if message.get('message_type') == 'summary'), None)

        if not summary:
            raise SnapshotRepositoryError('restic did not report a snapshot')

        return BackupSummary(summary.get('snapshot_id', ''), files_new=summary.get('files_new'), files_changed=summary.get('files_changed'), bytes_added=summary.get('data_added'))

    def _error(self, e: CmdExecProcessError) -> SnapshotRepositoryError:
        if e.code == self._repository_locked:
            return RepositoryLockedError(str(e))

        if e.code == self._repository_missing:
            return RepositoryMissingError(str(e))

        return SnapshotRepositoryError(str(e))

    def _gen_options(self) -> list:
        host = self._location.host
        # a repository without a password is only used next to unencrypted plain versions, see SnapshotRepository
        options = ['--insecure-no-password'] if self._password is None else []

        if self._location.protocol in ('ssh', 'sftp'):
            # restic starts ssh itself, with our usual ssh options
            cmd_prefix, ssh_opts = CmdExec.gen_ssh_opts(host)
            options += ['-o', f'sftp.command={shlex.join([*cmd_prefix, "ssh", *ssh_opts, CmdExec.gen_ssh_remote(host), "-s", "sftp"])}']

        if self._location.params.get('region'):
            options += ['-o', f's3.region={self._location.params["region"]}']

        return options

    def _gen_env(self) -> dict:
        cache_dir = os.path.join(self.cache_dir, 'restic')
        os.makedirs(cache_dir, mode=0o700, exist_ok=True)

        # secrets go through the environment, never the command line
        env = {**os.environ, 'RESTIC_REPOSITORY': self._gen_repository(), 'RESTIC_CACHE_DIR': cache_dir}

        if self._password is not None:
            env['RESTIC_PASSWORD'] = self._password
        host = self._location.host

        if self._location.protocol == 's3' and host.user and host.password:
            env.update({'AWS_ACCESS_KEY_ID': host.user, 'AWS_SECRET_ACCESS_KEY': host.password})

        if self._location.protocol in ('ssh', 'sftp'):
            env = CmdExec.gen_ssh_env(host, env) or env

        return env

    def _gen_repository(self) -> str:
        host = self._location.host
        address = f'{host.host}:{host.port}' if host.port else host.host

        if self._location.protocol in ('ssh', 'sftp'):
            user = f'{host.user}@' if host.user else ''
            # the double slash makes the path absolute
            return f'sftp://{user}{address}/{self._location.path}'

        if self._location.protocol == 's3':
            return f's3:{address}{self._location.path}'

        return self._location.path
