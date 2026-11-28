import os
import re
import json
import datetime
import shlex
import shutil
import subprocess
from usbackup.libraries.cmd_exec import CmdExec, CmdExecProcessError
from usbackup.models.path import PathModel

__all__ = ['Restic', 'ResticError', 'ResticLockedError']

class ResticError(Exception):
    pass

class ResticLockedError(ResticError):
    pass

class Restic:
    # the "repository does not exist" exit code (10) appeared in 0.17
    min_version: tuple[int, int] = (0, 17)
    # set by the manager, see configure()
    cache_dir: str | None = None
    lock_dir: str | None = None
    mount_dir: str | None = None
    _repository_missing: int = 10
    _repository_locked: int = 11

    def __init__(self, path: PathModel, password: str, *, bwlimit: int | None = None) -> None:
        self._path: PathModel = path
        self._password: str = password
        self._bwlimit: int | None = bwlimit

    @classmethod
    def configure(cls, *, cache_dir: str, lock_dir: str, mount_dir: str) -> None:
        cls.cache_dir = cache_dir
        cls.lock_dir = lock_dir
        cls.mount_dir = mount_dir

    @classmethod
    def check_version(cls) -> None:
        """
        Fail if restic is missing or older than min_version.
        """
        if not shutil.which('restic'):
            raise ResticError('restic is not installed')

        output = subprocess.run(['restic', 'version'], capture_output=True, text=True).stdout
        match = re.match(r'restic (\d+)\.(\d+)', output)

        if not match:
            raise ResticError(f'Could not read the restic version from "{output.strip()}"')

        if (int(match.group(1)), int(match.group(2))) < cls.min_version:
            raise ResticError(f'restic {match.group(1)}.{match.group(2)} is too old, at least {cls.min_version[0]}.{cls.min_version[1]} is needed')

    async def exists(self) -> bool:
        try:
            # read-only, so it never waits for or disturbs a prune
            await self._exec(['cat', 'config', '--no-lock'])
        except CmdExecProcessError as e:
            if e.code == self._repository_missing:
                return False

            raise

        return True

    async def init(self) -> None:
        """
        Create the repository, one init at a time since concurrent inits damage it.
        """
        # an unmounted disk leaves an empty mount folder, a repository created there would fill the system disk
        if self._path.protocol == 'restic+local':
            parent = os.path.dirname(self._path.path.rstrip('/'))

            if not os.path.isdir(parent) or not os.listdir(parent):
                raise ResticError(f'Repository not found and "{parent}" is missing or empty (is the disk mounted?)')

        await self._exec(['init'])

    async def snapshots(self, tag: str | None = None) -> list[dict]:
        try:
            # listing never takes a lock, so it neither waits for nor disturbs a prune of the repository
            output = await self._exec(['snapshots', '--json', '--no-lock', *(['--tag', tag] if tag else [])])
        except CmdExecProcessError as e:
            # before the first replication there is no repository, so no snapshots either
            if e.code == self._repository_missing:
                return []
            
            raise
        
        return json.loads(output or '[]')

    async def backup(self, src: PathModel, tag: str, time: datetime.datetime) -> dict:
        """
        Back up the local folder src as a snapshot tagged with tag and dated time, and return restic's summary.
        """
        mount_point = self.snapshot_root(tag)
        os.makedirs(mount_point, mode=0o700, exist_ok=True)

        # hard-linked versions change every file's ctime, so only content changes count, and the snapshot is dated like the version it copies
        backup = ['backup', '--json', '--ignore-ctime', '--tag', tag, '--time', time.strftime('%Y-%m-%d %H:%M:%S'), *(['--limit-upload', str(self._bwlimit)] if self._bwlimit else []), mount_point]
        # the bind mount only exists in a private mount namespace, which disappears with the process
        mount = ['unshare', '--mount', '--propagation', 'private', 'sh', '-c', 'mount --bind "$1" "$2" && shift 2 && exec "$@"', 'sh', src.path, mount_point]

        output = await self._exec(backup, prefix=mount)
        messages = [json.loads(line) for line in output.splitlines() if line.startswith('{')]
        summary = next((message for message in messages if message.get('message_type') == 'summary'), None)

        if not summary:
            raise ResticError('restic did not report a snapshot')

        return summary

    def snapshot_root(self, tag: str) -> str:
        """
        The path a version is saved under in its snapshots, the same for every snapshot of a source.
        """
        return os.path.join(self.mount_dir, tag)

    async def ls(self, snapshot_id: str, path: str) -> list[str]:
        """
        The paths of path and of what it directly contains in the snapshot, empty if path isn't there.
        """
        output = await self._exec(['ls', '--json', '--no-lock', snapshot_id, path])
        nodes = [json.loads(line) for line in output.splitlines() if line.startswith('{')]

        return [node['path'] for node in nodes if node.get('struct_type') == 'node']

    async def restore(self, snapshot_id: str, folder: str, include: str, target: str) -> None:
        """
        Restore folder of the snapshot into target, or only include (relative to folder) when given.
        """
        # include is a pattern, so the characters of a pattern in a file name have to be escaped
        pattern = re.sub(r'([\[\]*?\\])', r'\\\1', include)

        await self._exec(['restore', f'{snapshot_id}:{folder}', '--target', target, '--sparse', *(['--include', f'/{pattern}'] if include else [])])

    async def mount(self, target: str) -> None:
        """
        Serve the repository read-only at target, until restic is stopped.
        """
        await self._exec(['mount', target])

    async def forget(self, snapshot_id: str) -> None:
        await self._exec(['forget', snapshot_id])

    async def prune(self) -> None:
        await self._exec(['prune'])

    async def check(self) -> None:
        # the cache holds the metadata already, without it every check downloads all of it again
        await self._exec(['check', '--with-cache'])

    async def _exec(self, args: list, *, prefix: list = []) -> str:
        try:
            return await CmdExec.exec([*prefix, 'restic', *self._gen_options(), *args], env=self._gen_env())
        except CmdExecProcessError as e:
            if e.code == self._repository_locked:
                raise ResticLockedError(str(e)) from e

            raise

    def _gen_options(self) -> list:
        host = self._path.host
        options = []

        if self._path.protocol == 'restic+sftp':
            # restic starts ssh itself, with our usual ssh options
            cmd_prefix, ssh_opts = CmdExec.gen_ssh_opts(host)
            remote = f'{host.user}@{host.host}' if host.user else host.host
            options += ['-o', f'sftp.command={shlex.join([*cmd_prefix, "ssh", *ssh_opts, remote, "-s", "sftp"])}']

        if self._path.params.get('region'):
            options += ['-o', f's3.region={self._path.params["region"]}']

        return options

    def _gen_env(self) -> dict:
        os.makedirs(self.cache_dir, mode=0o700, exist_ok=True)

        # secrets go through the environment, never the command line
        env = {**os.environ, 'RESTIC_REPOSITORY': self._gen_repository(), 'RESTIC_PASSWORD': self._password, 'RESTIC_CACHE_DIR': self.cache_dir}
        host = self._path.host

        if self._path.protocol == 'restic+s3' and host.user and host.password:
            env.update({'AWS_ACCESS_KEY_ID': host.user, 'AWS_SECRET_ACCESS_KEY': host.password})

        if self._path.protocol == 'restic+sftp':
            env = CmdExec.gen_ssh_env(host, env) or env

        return env

    def _gen_repository(self) -> str:
        host = self._path.host
        address = f'{host.host}:{host.port}' if host.port else host.host

        if self._path.protocol == 'restic+sftp':
            user = f'{host.user}@' if host.user else ''
            # the double slash makes the path absolute
            return f'sftp://{user}{address}/{self._path.path}'

        if self._path.protocol == 'restic+s3':
            return f's3:{address}{self._path.path}'

        return self._path.path
