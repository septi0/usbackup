import os
import fcntl
import logging
import signal
import yaml
import datetime
import asyncio
import json
import re
import shutil
from logging.handlers import TimedRotatingFileHandler
from dotenv import dotenv_values
from usbackup.libraries.cleanup_queue import CleanupQueue
from usbackup.libraries.cmd_exec import CmdExec, CmdExecProcessError
from usbackup.libraries.checksums import ChecksumsError
from usbackup.libraries.fs import FsError
from usbackup.libraries.fs_transfer import FsTransferError
from usbackup.libraries.datastore import Datastore
from usbackup.libraries.snapshot_repository import SnapshotRepository, SnapshotRepositoryError
from usbackup.libraries.snapshot_backends import backends
from usbackup.libraries.stream_transform import StreamTransformError
from usbackup.models.usbackup import UsBackupModel
from usbackup.models.job import JobModel
from usbackup.models.source import SourceModel
from usbackup.models.handler_base import HandlerBaseModel
from usbackup.services.job import JobService
from usbackup.services.storage import StorageService
from usbackup.services.restore_runner import RestoreRunner
from usbackup.services.mount_runner import MountRunner
from usbackup.services.ls_runner import LsRunner
from usbackup.services.verify_runner import VerifyRunner
from usbackup.services.notifier import NotifierService
from usbackup.services.version_writer import VersionWriterError
from usbackup.handlers.backup import BackupHandlerError
from usbackup.handlers.notification import NotificationHandlerError
from usbackup.exceptions import UsBackupRuntimeError, GracefulExit
from usbackup.utils.logging import OperationalErrorFormatter
from typing import Any

__all__ = ['UsBackupManager']

class UsBackupManager:
    # like cron, clock changes of up to 3 hours (daylight saving time) are followed minute by minute, larger ones restart the schedule
    _max_clock_jump: int = 180
    # sources read side by side by listing commands, at most one per core and never more than sshd accepts at once by default (MaxStartups 10)
    _max_parallel_reads: int = 8
    # tools usbackup runs on this server whatever the config, the others are declared by the config models (required_tools)
    _core_tools: list[str] = ['sh', 'ssh', 'rsync', 'cat', 'mkdir', 'ls', 'rm', 'mv', 'ln', 'readlink', 'test', 'find', 'xargs', 'sha256sum']
    
    def __init__(self, *, log_file: str | None = None, log_level: str | None = None, config_file: str | None = None, alt_job: dict | None = None) -> None:
        self._pid_filepath: str = self._get_pid_filepath()

        self._logger: logging.Logger = self._logger_factory(log_file, log_level)
        self._model: UsBackupModel = UsBackupModel(**self._load_config(config_file=config_file, alt_job=alt_job))
        datastore_filepath = self._get_datastore_filepath()

        self._datastore: Datastore = Datastore(datastore_filepath)
        self._cleanup: CleanupQueue = CleanupQueue(datastore=self._datastore, lock_dir=os.path.join(os.path.dirname(datastore_filepath), 'cleanup'))
        self._configure_repositories()
    
    def check_tools(self) -> None:
        """ Fail if a tool needed on this server, by usbackup itself or by the config, is missing."""
        tools = {tool: 'core' for tool in self._core_tools}
        
        for model in [*self._model.sources, *self._model.storages, *self._model.jobs, *self._model.notifiers]:
            tools.update(model.required_tools())
        
        missing = [f'{tool} ({reason})' for tool, reason in tools.items() if not shutil.which(tool)]
        
        if missing:
            raise UsBackupRuntimeError(f'Missing tools on this server: {", ".join(missing)}')
        
        # deduplicated handlers keep their parts in a repository of the same backends
        handler_formats = ['deduplicated' for source in self._model.sources for handler in source.handlers if handler.deduplicated]
        
        for backend in dict.fromkeys(backend for format in [*[storage.format for storage in self._model.storages], *handler_formats] for backend in backends.get(format, [])):
            try:
                warning = backend.check_requirements()
            except SnapshotRepositoryError as e:
                raise UsBackupRuntimeError(str(e))
            
            if warning:
                self._logger.warning(warning)
            
            if backend.needs_root and os.getuid() != 0 and any(backend in backends.get(storage.format, []) for storage in self._model.storages):
                storages = [storage.name for storage in self._model.storages if backend in backends.get(storage.format, [])]
                raise UsBackupRuntimeError(f'Storages {", ".join(storages)} need UsBackup to run as root, {backend.name} mounts the versions it backs up')
    
    def run_once(self, job_name: str | None = None, *, limit: list[str] | None = None, exclude: list[str] | None = None) -> bool:
        """ Run a job once, without scheduling: the configured job with the given name, otherwise the job built from the command line. Returns True if the job completed successfully."""
        job = self._job_factory(self._get_job_model(job_name) if job_name else self._model.jobs[0], limit=limit, exclude=exclude)
        
        return self._run_main(self._do_run_once, job) is True
    
    def prune(self, job_name: str, *, limit: list[str] | None = None, exclude: list[str] | None = None, dry_run: bool = False) -> bool:
        """ Apply the retention policies of a configured job, without running it. Returns True if every source was pruned."""
        job_model = self._get_job_model(job_name)
        
        if not job_model.retention_policy and not job_model.sources_retention_policy:
            raise UsBackupRuntimeError(f'Job "{job_name}" has no retention policy')
        
        job = self._job_factory(job_model, limit=limit, exclude=exclude)
        
        # a dry run only reads, so it never runs cleanup jobs either
        return self._run_main(job.prune, dry_run=dry_run, recover=not dry_run) is True
    
    def run_forever(self) -> bool:
        """ Run the backup job forever, scheduling it every minute. Returns False if the service failed."""
        # held until the cleanup jobs are done, so a new service never starts while this one still cleans up
        pid_file = self._acquire_pid_file()
        
        if pid_file is None:
            self._logger.error("Service is already running")
            return False
        
        try:
            return self._run_main(self._do_run_forever) is not False
        finally:
            self._release_pid_file(pid_file)
    
    def versions(self, storage: str | None, source: str | None, format: str) -> str | bool:
        """ Read the versions on a storage: per source without a source name, otherwise the versions of that source."""
        # a read only query never runs cleanup jobs, which may need slow or unreachable remote hosts
        return self._run_main(self._get_versions, storage, source, format, recover=False)
    
    def restore(self, storage: str | None, source: str, handler: str | None, target: str, *, version: str = 'latest', paths: list[str] | None = None) -> bool:
        """ Restore one handler of a version, or paths inside it, into an empty local folder. Returns True if it was restored."""
        # without root, owners can't be set and the files would silently belong to whoever restores them
        if os.getuid() != 0:
            raise UsBackupRuntimeError('Restore needs root, to keep the owners of the files')
        
        # - writes the one file to stdout instead of a folder
        if target != '-':
            target = self._check_empty_folder(target, 'Target', must_exist=False)
        
        paths = [self._get_handler_path(path) for path in paths or []]
        
        return self._run_main(self._restore, storage, source, handler, target, version, paths) is True
    
    def mount(self, storage: str | None, source: str, handler: str | None, mountpoint: str, *, version: str = 'latest') -> bool:
        """ Show one handler of a version read-only at an empty folder, until stopped. Returns False if it failed."""
        if os.getuid() != 0:
            raise UsBackupRuntimeError('Mount needs root')
        
        mountpoint = self._check_empty_folder(mountpoint, 'Mount point', must_exist=True)
        
        # stopping it (Ctrl-C, a closed terminal) is the normal way out, the cleanup jobs then unmount it
        return self._run_main(self._mount, storage, source, handler, mountpoint, version) is not False
    
    def ls(self, storage: str | None, source: str, handler: str | None, *, version: str = 'latest', path: str | None = None, format: str = 'text') -> str | bool:
        """ List what a handler of a version holds, one level, or the handlers of a version with several."""
        # the source folders are only readable by root
        if os.getuid() != 0:
            raise UsBackupRuntimeError('ls needs root')
        
        # a read only query never runs cleanup jobs, which may need slow or unreachable remote hosts
        return self._run_main(self._ls, storage, source, handler, version, self._get_handler_path(path or ''), format, recover=False)
    
    def verify(self, storage: str | None, source: str | None, *, part: int = 1, parts: int = 1) -> bool:
        """ Read back the versions on a storage and check them, of one source or of all, all data or one part. Returns True if all of it matched."""
        # the source folders are only readable by root
        if os.getuid() != 0:
            raise UsBackupRuntimeError('Verify needs root')
        
        return self._run_main(self._verify, storage, source, part, parts) is True
    
    def stats(self, format: str, size: bool = False) -> str | bool:
        """ Get the current stats of the backup service, optionally with the size of the latest versions."""
        # a read only query never runs cleanup jobs, which may need slow or unreachable remote hosts
        return self._run_main(self._get_stats, format=format, size=size, recover=False)
    
    def _load_config(self, *, config_file: str | None = None, alt_job: dict | None = None) -> dict:
        if not config_file:
            default_config_paths = [
                '/etc/usbackup',
                '/etc/opt/usbackup',
                os.path.expanduser('~/.config/usbackup'),
            ]

            for dir in default_config_paths:
                if os.path.isfile(os.path.join(dir, 'config.yml')):
                    config_file = os.path.join(dir, 'config.yml')
                    break

        if not config_file or not os.path.isfile(config_file):
            raise UsBackupRuntimeError("Config file does not exist")
        
        config_secrets_file = None
        
        if os.path.isfile(os.path.dirname(config_file) + '/secrets.env'):
            config_secrets_file = os.path.dirname(config_file) + '/secrets.env'

        with open(config_file, 'r') as f:                
            try:
                config = yaml.safe_load(f)
            except yaml.YAMLError as e:
                raise UsBackupRuntimeError(f"Failed to parse config file: {e}")
            
        if not isinstance(config, dict):
            raise UsBackupRuntimeError("Config file is empty or not a YAML mapping")
        
        if alt_job:
            config['jobs'] = [alt_job]
        
        return self._expand_config_secrets(config, config_secrets_file)

    def _expand_config_secrets(self, config: dict, config_secrets_file: str | None) -> dict:
        secrets = {}
        
        if config_secrets_file:
            try:
                secrets = dotenv_values(config_secrets_file)
            except Exception as e:
                raise UsBackupRuntimeError(f"Failed to load secrets file: {e}")
        
        undefined = []
        
        for key, value in config.items():
            config[key] = self._replace_config_secrets(value, secrets, undefined)
        
        # a placeholder kept as is would silently become the password, a value with more text around it may be a shell variable
        if undefined:
            raise UsBackupRuntimeError(f'secrets.env does not define: {", ".join(dict.fromkeys(undefined))}')
        
        return config

    def _replace_config_secrets(self, obj: Any, secrets: dict, undefined: list[str]) -> Any:
        if isinstance(obj, dict):
            return {k: self._replace_config_secrets(v, secrets, undefined) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [self._replace_config_secrets(item, secrets, undefined) for item in obj]
        elif isinstance(obj, str):
            placeholder = re.fullmatch(r'\$\{(\w+)\}', obj)
            
            if placeholder and placeholder.group(1) not in secrets:
                undefined.append(placeholder.group(1))
            
            return re.sub(r'\$\{(\w+)\}', lambda m: secrets.get(m.group(1), m.group(0)), obj)

        return obj

    def healthcheck(self, *, max_backup_age: int = 26, max_replication_age: int | None = None, max_verification_age: int | None = None) -> list[str] | bool:
        """ Check the service and the age of the last successful backups, replications and verifications. Returns the problems found."""
        # a read only query never runs cleanup jobs, which may need slow or unreachable remote hosts
        return self._run_main(self._get_health_problems, max_backup_age=max_backup_age, max_replication_age=max_replication_age, max_verification_age=max_verification_age, recover=False)
    
    def _get_pid_filepath(self) -> str:
        if os.getuid() == 0:
            return '/var/run/usbackup.pid'
        else:
            return os.path.expanduser('~/.usbackup.pid')
        
    def _get_ssh_control_dir(self) -> str:
        # a runtime directory keeps control socket paths short and is cleared on reboot
        if os.getuid() == 0:
            return '/run/usbackup/ssh'
        
        if os.environ.get('XDG_RUNTIME_DIR'):
            return os.path.join(os.environ['XDG_RUNTIME_DIR'], 'usbackup', 'ssh')
        
        return os.path.expanduser('~/.usbackup/ssh')
    
    def _configure_repositories(self) -> None:
        # the cache only speeds up runs and is rebuilt from the repository, the locks live next to it
        if os.getuid() == 0:
            base_dir = '/var/cache/usbackup'
        else:
            base_dir = os.path.expanduser('~/.cache/usbackup')
        
        SnapshotRepository.configure(cache_dir=base_dir, lock_dir=os.path.join(base_dir, 'locks'), run_dir=os.path.dirname(self._get_ssh_control_dir()))
    
    def _get_datastore_filepath(self) -> str:
        # not in the venv, which is rebuilt on Python upgrades
        if os.getuid() == 0:
            filepath = '/var/opt/usbackup/data.db'
        else:
            filepath = os.path.expanduser('~/.usbackup/data.db')

        directory = os.path.dirname(filepath)
        
        # the datastore holds cleanup entries with host credentials, so only its owner may read it
        os.makedirs(directory, mode=0o700, exist_ok=True)
        
        if os.stat(directory).st_uid == os.getuid():
            os.chmod(directory, 0o700)
            
        return filepath
    
    def _logger_factory(self, log_file: str | None, log_level: str | None) -> logging.Logger:
        levels = {
            "DEBUG": logging.DEBUG,
            "INFO": logging.INFO,
            "WARNING": logging.WARNING,
            "ERROR": logging.ERROR,
            "CRITICAL": logging.CRITICAL,
        }

        format = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

        if not log_level in levels:
            log_level = "INFO"

        logger = logging.getLogger()
        logger.setLevel(levels[log_level])

        if log_file:
            directory = os.path.dirname(log_file)
            
            # a bare file name goes in the current folder, which has no folder part to create
            if directory:
                os.makedirs(directory, exist_ok=True)
            
            handler = TimedRotatingFileHandler(log_file, when="midnight", backupCount=4)
        else:
            handler = logging.StreamHandler()

        handler.setLevel(levels[log_level])
        # an unreachable host, a wrong password or unexpected data is the world's fault, its traceback only shows when debugging
        one_line = (UsBackupRuntimeError, CmdExecProcessError, SnapshotRepositoryError, FsError, FsTransferError, BackupHandlerError, NotificationHandlerError, VersionWriterError, StreamTransformError, ChecksumsError) if levels[log_level] > logging.DEBUG else ()
        handler.setFormatter(OperationalErrorFormatter(format, one_line=one_line))

        logger.addHandler(handler)

        return logger
    
    def _notifier_factory(self, job_model: JobModel, handler_models: list[HandlerBaseModel]) -> NotifierService:
        notifier_logger = self._logger.getChild('notifier')

        return NotifierService(job_model, handler_models, logger=notifier_logger)
    
    def _get_job_model(self, name: str) -> JobModel:
        job_model = next((job for job in self._model.jobs if job.name == name), None)
        
        if not job_model:
            raise UsBackupRuntimeError(f'Job "{name}" does not exist')
        
        return job_model
    
    def _get_job_sources(self, model: JobModel) -> list[SourceModel]:
        return model.select_sources(self._model.sources)
    
    def _job_factory(self, model: JobModel, *, limit: list[str] | None = None, exclude: list[str] | None = None) -> JobService:
        source_models = self._get_job_sources(model)

        # a manual run of a configured job can be narrowed to some of its sources
        unknown_sources = [name for name in [*(limit or []), *(exclude or [])] if name not in [source.name for source in source_models]]
        
        if unknown_sources:
            raise UsBackupRuntimeError(f'Job "{model.name}" has no sources named: {", ".join(unknown_sources)}')
        
        if limit:
            source_models = [source for source in source_models if source.name in limit]
        
        if exclude:
            source_models = [source for source in source_models if source.name not in exclude]
            
        if not source_models:
            raise UsBackupRuntimeError("No sources left to backup after limit/exclude filters")
        
        dest = next((storage for storage in self._model.storages if storage.name == model.dest), None)
        
        if not dest:
            raise UsBackupRuntimeError(f"Job {model.name} has inexistent destination storage")
        
        replication_src = None
        
        if model.type == 'replication':
            replication_src = next((storage for storage in self._model.storages if storage.name == model.replicate), None)
            
            if not replication_src:
                raise UsBackupRuntimeError(f"Job {model.name} has inexistent replication storage")
            
        notifier = self._notifier_factory(model, self._model.notifiers)

        return JobService(model, source_models, replication_src, dest, cleanup=self._cleanup, datastore=self._datastore, notifier=notifier, logger=self._logger)
    
    def _sigterm_handler(self) -> None:
        raise GracefulExit
    
    def _run_main(self, main_task, *args, recover: bool = True, **kwargs) -> Any:
        output = None

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        loop.add_signal_handler(signal.SIGTERM, self._sigterm_handler)
        loop.add_signal_handler(signal.SIGINT, self._sigterm_handler)
        loop.add_signal_handler(signal.SIGQUIT, self._sigterm_handler)
        # a closed terminal or dropped ssh session stops cleanly too, instead of leaving locks or mounts behind, unless started with nohup
        if signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
            loop.add_signal_handler(signal.SIGHUP, self._sigterm_handler)
        
        if not CmdExec.enable_ssh_reuse(self._get_ssh_control_dir()):
            self._logger.warning(f'SSH connection reuse disabled: "{self._get_ssh_control_dir()}" is not a private directory with a short enough path')
            
        # only entries of processes that are no longer alive are recovered
        try:
            if recover:
                if self._cleanup.has_orphans():
                    self._logger.warning("Cleanup queue has items. Possible crash detected. Running cleanup jobs")
                
                # also removes empty queues left by dead processes
                loop.run_until_complete(self._cleanup.consume_orphans())
        except Exception as e:
            self._logger.exception(f'Failed to recover from crash: {e}')

        try:
            output = loop.run_until_complete(main_task(*args, **kwargs))
        except GracefulExit:
            self._logger.info("Received termination signal")
        except UsBackupRuntimeError as e:
            # an expected problem, like a storage that isn't mounted, needs no traceback
            self._logger.error(e)
            output = False
        except (Exception) as e:
            self._logger.exception(e)
            output = False
        finally:
            try:
                # stop running tasks first so cleanup jobs do not race with them
                self._cancel_tasks(loop)
                
                # run cleanup jobs before exiting
                self._logger.debug("Running cleanup jobs")
                
                # failed cleanup jobs stay queued and are retried by the next start
                try:
                    loop.run_until_complete(self._cleanup.consume_all())
                except Exception as e:
                    self._logger.exception(f'Failed to run cleanup jobs: {e}')
                
                loop.run_until_complete(CmdExec.close_ssh_connections())
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                self._cleanup.close()
                asyncio.set_event_loop(None)
                loop.close()

        return output
    
    def _cancel_tasks(self, loop: asyncio.AbstractEventLoop) -> None:
        tasks = asyncio.all_tasks(loop=loop)

        if not tasks:
            return

        # asyncio's own tasks (e.g. connecting a new process's pipes) end by themselves, cancelled they can hang Python 3.12 and 3.13
        asyncio_dir = os.path.dirname(asyncio.__file__) + os.sep
        own = [task for task in tasks if not task.get_coro().cr_code.co_filename.startswith(asyncio_dir)]

        self._logger.info(f"Cancelling {len(own)} running task(s)")

        for task in own:
            task.cancel()

        loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))

        for task in tasks:
            if task.cancelled():
                continue

            if task.exception() is not None:
                loop.call_exception_handler({
                    'message': 'Unhandled exception during task cancellation',
                    'exception': task.exception(),
                    'task': task,
                })
                
    async def _do_run_once(self, job: JobService) -> bool:
        self._datastore.set('last_manual_run', datetime.datetime.now())
        
        return await job.run()
        
    async def _do_run_forever(self) -> bool:
        job_models = self._model.jobs
        
        if not job_models:
            self._logger.error("No jobs found in config")
            return False
        
        jobs = []
        
        for job_model in job_models:
            jobs.append(self._job_factory(job_model))
        
        self._logger.info(f'Starting service with pid {os.getpid()}')

        last_minute = datetime.datetime.now().replace(second=0, microsecond=0) - datetime.timedelta(minutes=1)

        # every wall clock minute is checked once, like cron, also when daylight saving time moves the clock
        while True:
            now = datetime.datetime.now().replace(second=0, microsecond=0)
            elapsed = int((now - last_minute).total_seconds() // 60)

            if elapsed > self._max_clock_jump:
                self._logger.warning(f'Clock jumped forward by {elapsed} minutes. Jobs due in the skipped minutes are not run')
                asyncio.create_task(self._run_due_jobs(jobs, [now]))
                last_minute = now
            elif elapsed > 1:
                # minutes skipped by a forward clock change or a short stall still get their jobs run, once
                self._logger.warning(f'Clock jumped forward by {elapsed} minutes. Running the jobs due in the skipped minutes')
                asyncio.create_task(self._run_due_jobs(jobs, [last_minute + datetime.timedelta(minutes=minute) for minute in range(1, elapsed + 1)]))
                last_minute = now
            elif elapsed == 1:
                asyncio.create_task(self._run_due_jobs(jobs, [now]))
                last_minute = now
            elif elapsed < -self._max_clock_jump:
                self._logger.warning(f'Clock jumped back by {-elapsed} minutes. The schedule continues from the new time')
                asyncio.create_task(self._run_due_jobs(jobs, [now]))
                last_minute = now

            # after a short backward change (e.g. daylight saving time ending) the minutes that already ran are not run again

            current = datetime.datetime.now()
            time_left = (current.replace(second=0, microsecond=0) + datetime.timedelta(minutes=1) - current).total_seconds()

            self._logger.debug(f'Next run in {time_left} s')

            await asyncio.sleep(time_left)

    def _acquire_pid_file(self) -> int | None:
        """
        Lock and write the pid file, held for the whole service lifetime. Returns None if another service holds it.
        """
        pid_file = os.open(self._pid_filepath, os.O_RDWR | os.O_CREAT, 0o644)
        
        # the lock is released by the kernel when the service dies, so a stale pid file never blocks a new service
        try:
            fcntl.flock(pid_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(pid_file)
            return None
        
        os.ftruncate(pid_file, 0)
        os.write(pid_file, str(os.getpid()).encode('utf-8'))
        
        return pid_file
    
    def _release_pid_file(self, pid_file: int) -> None:
        try:
            os.unlink(self._pid_filepath)
            self._logger.info(f"Removed pid file {self._pid_filepath}")
        except OSError as e:
            self._logger.error(f"Failed to remove pid file {self._pid_filepath}: {e}")
        
        os.close(pid_file)
    
    def _is_service_running(self) -> bool:
        try:
            pid_file = os.open(self._pid_filepath, os.O_RDONLY)
        except FileNotFoundError:
            return False
        
        # the running service holds an exclusive lock on its pid file
        try:
            fcntl.flock(pid_file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(pid_file)
        
        return False
            
    async def _get_versions(self, storage_name: str | None, source: str | None, format: str) -> str:
        if source:
            storage = await self._get_source_storage(storage_name, source)
            versions = await storage.get_versions(source)
            
            if not versions and not storage.is_configured(source):
                raise UsBackupRuntimeError(f'Source "{source}" is neither in the config nor on storage "{storage.name}"')
            
            return self._format_versions(versions, format)
        
        storage = await self._get_given_storage(storage_name)
        names = await storage.get_source_names()
        # a remote storage answers slowly, so its sources are read in parallel
        semaphore = asyncio.Semaphore(min(len(os.sched_getaffinity(0)), self._max_parallel_reads))
        
        async def read(name: str) -> list[dict]:
            async with semaphore:
                return await storage.get_versions(name)
        
        # every read ends before a failure is raised, so no restic process is left running
        results = await asyncio.gather(*[read(name) for name in names], return_exceptions=True)

        for result in results:
            if isinstance(result, BaseException):
                raise result

        overview = []

        for name, versions in zip(names, results):
            complete = [version['version'] for version in versions if version['state'] == 'complete']
            
            overview.append({
                'source': name,
                'in_config': storage.is_configured(name),
                'versions': len(complete),
                'oldest': complete[0] if complete else None,
                'newest': complete[-1] if complete else None,
                'running': any(version['state'] == 'in progress' for version in versions),
                'incomplete': len([version for version in versions if version['state'] == 'incomplete']),
            })
        
        return self._format_versions_overview(overview, format)
    
    async def _restore(self, storage_name: str | None, source: str, handler: str | None, target: str, version: str, paths: list[str]) -> bool:
        storage = await self._get_source_storage(storage_name, source)
        context = storage.context(source)
        
        await RestoreRunner(context, None, cleanup=self._cleanup, logger=self._logger.getChild(source)).run(version, handler, paths, target)
        
        return True
    
    async def _ls(self, storage_name: str | None, source: str, handler: str | None, version: str, path: str, format: str) -> str:
        storage = await self._get_source_storage(storage_name, source)
        
        entries = await LsRunner(storage.context(source), None, cleanup=self._cleanup, logger=self._logger.getChild(source)).run(version, handler, path)
        
        return self._format_entries(entries, format)
    
    async def _mount(self, storage_name: str | None, source: str, handler: str | None, mountpoint: str, version: str) -> None:
        storage = await self._get_source_storage(storage_name, source)
        
        await MountRunner(storage.context(source), None, cleanup=self._cleanup, logger=self._logger.getChild(source)).run(version, handler, mountpoint)
    
    async def _verify(self, storage_name: str | None, source: str | None, part: int, parts: int) -> bool:
        storage = await self._get_source_storage(storage_name, source) if source else await self._get_given_storage(storage_name)
        failed = []
        
        # one source at a time, each under its lock, like a verify job
        for name in [source] if source else await storage.get_source_names():
            context = storage.context(name)
            logger = self._logger.getChild(name)
            
            # all sources of the config are looked for, the ones never copied to this storage have nothing to verify
            if not source and not await context.destination_exists():
                continue
            
            try:
                await VerifyRunner(context, None, cleanup=self._cleanup, logger=logger).run(part, parts)
            except Exception as e:
                logger.error(f'Verify failed. {e}')
                failed.append(name)
        
        if failed:
            raise UsBackupRuntimeError(f'Verify failed for: {", ".join(failed)}')
        
        return True
    
    def _check_empty_folder(self, path: str, label: str, *, must_exist: bool) -> str:
        # resolved like the mount table lists it, so a mount through a symlink is found again to unmount it
        path = os.path.realpath(path)
        
        if (must_exist or os.path.exists(path)) and (not os.path.isdir(path) or os.listdir(path)):
            raise UsBackupRuntimeError(f'{label} "{path}" must be an empty folder{"" if must_exist else ", or not exist yet"}')
        
        # anything put there would mix with the backups, or be taken for a source
        inside = [model.name for model in self._model.storages if model.path.is_local and os.path.commonpath([path, os.path.realpath(model.path.path)]) == os.path.realpath(model.path.path)]
        
        if inside:
            raise UsBackupRuntimeError(f'{label} "{path}" is inside storage "{inside[0]}"')
        
        return path
    
    async def _get_storage(self, name: str) -> StorageService:
        storage_model = next((storage for storage in self._model.storages if storage.name == name), None)
        
        if not storage_model:
            raise UsBackupRuntimeError(f'Storage "{name}" does not exist')
        
        storage = StorageService(storage_model, self._model.sources, logger=self._logger.getChild(name))
        await storage.ensure_available()
        
        return storage
    
    async def _get_given_storage(self, name: str | None) -> StorageService:
        # with a single storage in the config there's nothing to choose
        if not name and len(self._model.storages) != 1:
            raise UsBackupRuntimeError(f'--storage is required, the storages are: {", ".join(storage.name for storage in self._model.storages)}')
        
        return await self._get_storage(name or self._model.storages[0].name)
    
    async def _get_source_storage(self, name: str | None, source: str) -> StorageService:
        # a source is usually backed up into a single storage, which then needs no --storage, several are never guessed
        if not name:
            backed_up = list(dict.fromkeys(job.dest for job in self._model.jobs if job.type == 'backup' and source in [model.name for model in self._get_job_sources(job)]))
            
            storages = ", ".join(storage.name for storage in self._model.storages)

            # a source no longer in the config can still be on a storage
            if not backed_up:
                raise UsBackupRuntimeError(f'Source "{source}" isn\'t backed up by any job, give --storage to look for it on a storage: {storages}')

            if len(backed_up) > 1:
                raise UsBackupRuntimeError(f'--storage is required for "{source}", the storages are: {storages}')
            
            name = backed_up[0]
        
        return await self._get_storage(name)
    
    def _get_handler_path(self, path: str) -> str:
        # relative to the handler folder, with or without a leading slash, and never outside it
        path = os.path.normpath(path.lstrip('/')) if path.strip('/') else ''
        
        if path == '..' or path.startswith('../'):
            raise UsBackupRuntimeError(f'Invalid path "{path}", it must stay inside the handler folder')
        
        return path
    
    def _format_versions(self, versions: list[dict], format: str) -> str:
        complete = [version['version'] for version in versions if version['state'] == 'complete']
        
        # latest is what a restore picks by default: the newest complete version
        for version in versions:
            version['latest'] = bool(complete) and version['version'] == complete[-1]
        
        if format == 'json':
            return json.dumps([{**version, 'date': str(version['date'])} for version in versions])
        
        rows = [['VERSION', 'DATE', '']]
        rows += [[version['version'], str(version['date']), 'latest' if version['latest'] else '' if version['state'] == 'complete' else version['state']] for version in versions]
        
        return self._format_table(rows) if versions else 'No versions'
    
    def _format_entries(self, entries: list, format: str) -> str:
        types = {'f': 'file', 'd': 'folder', 'l': 'symlink'}
        
        if format == 'json':
            return json.dumps([{'name': entry.name, 'type': types.get(entry.type, 'other'), 'size': None if entry.type == 'd' else entry.size} for entry in entries])
        
        rows = [['NAME', 'SIZE']]
        rows += [[entry.name + '/' if entry.type == 'd' else entry.name, '-' if entry.type == 'd' else self._format_size(entry.size)] for entry in entries]
        
        return self._format_table(rows) if entries else 'Empty'
    
    def _format_size(self, size: int) -> str:
        for unit in ('B', 'KiB', 'MiB', 'GiB'):
            if size < 1024:
                return f'{size} {unit}' if unit == 'B' else f'{size:.1f} {unit}'
            
            size /= 1024
        
        return f'{size:.1f} TiB'
    
    def _format_versions_overview(self, overview: list[dict], format: str) -> str:
        if format == 'json':
            return json.dumps(overview)
        
        rows = [['SOURCE', 'VERSIONS', 'OLDEST', 'NEWEST', '']]
        
        for entry in overview:
            notes = ['not in config'] if not entry['in_config'] else []
            notes += ['run in progress'] if entry['running'] else []
            notes += [f'{entry["incomplete"]} incomplete'] if entry['incomplete'] else []
            
            rows.append([entry['source'], str(entry['versions']), entry['oldest'] or '-', entry['newest'] or '-', ', '.join(notes)])
        
        return self._format_table(rows)
    
    def _format_stats_table(self, entries: dict) -> str:
        # one line per source, so a failed one stands out among many
        size = any('size' in entry for entry in entries.values())
        rows = [['SOURCE', 'LAST RUN', 'RESULT', 'LAST SUCCESS', 'ELAPSED', *(['SIZE'] if size else [])]]
        
        for name, entry in entries.items():
            # a command's last line says why it stopped, its first ones what it started
            result = entry['error'].splitlines()[-1][:80] if entry['error'] else 'ok'
            rows.append([name, (entry['date'] or '-')[:19], result, (entry['last_success'] or '-')[:19], (entry['elapsed'] or '-').split('.')[0], *([entry.get('size', '-')] if size else [])])
        
        return self._format_table(rows)
    
    def _format_table(self, rows: list[list[str]]) -> str:
        widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
        
        return '\n'.join('  '.join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows)
    
    async def _get_stats(self, format: str, size: bool = False) -> str:
        sources = [source.name for source in self._model.sources]
        storages = [storage.name for storage in self._model.storages]
        
        # entries of sources and storages removed from the config are not shown
        backups = {name: self._get_stats_entry(backup) for name, backup in self._datastore.get('backups', {}).items() if name in sources}
        replications = self._get_storage_stats('replications', sources, storages)
        verifications = self._get_storage_stats('verifications', sources, storages)
        
        # only measured on request, since it reads every file of the latest versions
        if size:
            for entry in [*backups.values(), *[replication for entries in replications.values() for replication in entries.values()]]:
                entry['size'] = await self._get_latest_version_size(entry['dest'])
        
        stats = {
            'service_running': self._is_service_running(),
            'last_manual_run': str(self._datastore.get('last_manual_run', '')),
            'last_scheduled_run': str(self._datastore.get('last_scheduled_run', '')),
            'backups': backups,
            'replications': replications,
            'verifications': verifications,
        }
        
        return self._format_stats(stats, format)
    
    async def _get_health_problems(self, max_backup_age: int, max_replication_age: int | None, max_verification_age: int | None) -> list[str]:
        problems = []
        scheduled_jobs = [job for job in self._model.jobs if job.schedule != 'manual']
        
        if any(job.type == 'backup' for job in scheduled_jobs) and not self._is_service_running():
            problems.append('Service is not running')
        
        backups = self._datastore.get('backups', {})
        
        # a source shared by several jobs is checked once
        for name in dict.fromkeys(source.name for job in scheduled_jobs if job.type == 'backup' for source in self._get_job_sources(job)):
            problems += self._check_health_entry(f'{name}: backup', backups.get(name), max_backup_age)
        
        # replications and verifications are only checked on request, since they are often run by hand (e.g. to a removable disk)
        for job_type, key, label, max_age in (('replication', 'replications', 'replication to', max_replication_age), ('verify', 'verifications', 'verification of', max_verification_age)):
            if max_age is None:
                continue
            
            entries = self._datastore.get(key, {})
            
            for job in [job for job in self._model.jobs if job.type == job_type]:
                for source in self._get_job_sources(job):
                    problems += self._check_health_entry(f'{source.name}: {label} "{job.dest}"', entries.get(job.dest, {}).get(source.name), max_age)
        
        return problems
    
    def _check_health_entry(self, label: str, entry: dict | None, max_age: int) -> list[str]:
        if not entry:
            return [f'{label} never ran']
        
        if entry.get('error'):
            return [f'{label} failed: {entry["error"].splitlines()[-1]}']
        
        # entries written before the last success was recorded only have the date of their last run
        last_success = entry.get('last_success') or entry.get('date')
        
        if not last_success:
            return [f'{label} never succeeded']
        
        age = (datetime.datetime.now() - last_success).total_seconds() / 3600
        
        if age > max_age:
            return [f'{label} last succeeded {age:.0f} hours ago']
        
        return []
    
    async def _get_latest_version_size(self, dest: str | None) -> str:
        latest = os.path.join(dest, 'latest') if dest and os.path.isabs(dest) else None
        
        # remote storages and versions that are not there (e.g. on an unplugged removable disk) are not measured
        if not latest or not os.path.isdir(latest):
            return 'unavailable'
        
        size = await self._measure(os.path.realpath(latest))
        repositories = os.path.join(dest, 'repositories')
        
        # deduplicated handlers keep their data there, for all versions together, so it is shown on its own
        if os.path.isdir(repositories):
            size += f' + repository {await self._measure(repositories)}'
        
        return size
    
    async def _measure(self, path: str) -> str:
        try:
            output = await CmdExec.exec(['du', '-s', '--block-size=1', path])
        except Exception as e:
            self._logger.warning(f'Failed to measure "{path}": {e}')
            return 'unavailable'
        
        return self._format_size(int(output.split()[0]))
    
    def _get_storage_stats(self, key: str, sources: list[str], storages: list[str]) -> dict:
        # kept per storage
        return {storage: {name: self._get_stats_entry(entry) for name, entry in entries.items() if name in sources} for storage, entries in self._datastore.get(key, {}).items() if storage in storages}
    
    def _get_stats_entry(self, entry: dict) -> dict:
        # entries written by older releases, e.g. by a prune, may lack some fields
        return {
            'date': str(entry['date']) if 'date' in entry else None,
            'elapsed': str(entry['elapsed']) if 'elapsed' in entry else None,
            'error': entry.get('error'),
            'last_success': str(entry['last_success']) if 'last_success' in entry else None,
            'dest': entry.get('dest'),
        }
    
    async def _run_due_jobs(self, jobs: list[JobService], minutes: list[datetime.datetime]) -> None:
        tasks = []
            
        # a job due in several of the minutes is still run once
        for job in jobs:
            if not any(job.is_job_due(minute) for minute in minutes):
                continue
            
            if job.is_running:
                self._logger.warning(f"Job {job.name} is due but its previous run is still in progress. Skipping it")
                continue
            
            self._logger.info(f"Job {job.name} is due. Running it")
            tasks.append(asyncio.create_task(job.run(), name=job.name))
        
        if not tasks:
            self._logger.debug('No jobs due')
            return
        
        self._logger.info(f"Running {len(tasks)} jobs")
        
        self._datastore.set('last_scheduled_run', datetime.datetime.now())
        
        if len(tasks) > 1:
            self._logger.warning('More than one job run concurrently. Performance may be degraded')
                
        await asyncio.gather(*tasks, return_exceptions=True)
        
        for task in tasks:
            if isinstance(task.exception(), Exception):
                self._logger.exception(task.exception())
                
    def _format_stats(self, stats: dict, format: str) -> str:
        if format == 'json':
            return json.dumps(stats)
        
        if format == 'text':
            output = [
                f"Service running: {stats['service_running']}",
                f"Last manual run: {stats['last_manual_run']}",
                f"Last scheduled run: {stats['last_scheduled_run']}",
                '',
                'Backups:',
                self._format_stats_table(stats['backups']),
            ]
            
            for storage, replications in stats['replications'].items():
                output += ['', f'Replications to "{storage}":', self._format_stats_table(replications)]
            
            for storage, verifications in stats['verifications'].items():
                output += ['', f'Verifications of "{storage}":', self._format_stats_table(verifications)]
            
            return '\n'.join(output)
        
        raise UsBackupRuntimeError(f"Unknown format {format}")