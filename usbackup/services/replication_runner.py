import os
import logging
import datetime
import io
from usbackup.libraries.cleanup_queue import CleanupQueue
from usbackup.libraries.fs_transfer import FsTransfer
from usbackup.models.version import BackupVersionModel
from usbackup.models.retention_policy import RetentionPolicyModel
from usbackup.models.result import ResultModel
from usbackup.models.path import PathModel
from usbackup.services.runner import Runner
from usbackup.services.context import ContextService
from usbackup.exceptions import UsBackupRuntimeError

__all__ = ['Runner']

class ReplicationRunner(Runner):
    def __init__(self, context: ContextService, retention_policy: RetentionPolicyModel | None, *, mode: str = 'incremental', bwlimit: int | None = None, encrypt_to: list[str] = [], encrypt_password: str | None = None, cleanup: CleanupQueue, logger: logging.Logger) -> None:
        super().__init__(context, retention_policy, cleanup=cleanup, logger=logger)
        self._mode: str = mode
        self._bwlimit: int | None = bwlimit
        self._encrypt_to: list[str] = encrypt_to
        self._encrypt_password: str | None = encrypt_password
        
    async def run(self, replicate_context: ContextService) -> ResultModel:
        run_time = datetime.datetime.now()
        
        # only a completed version is replicated, never one that is still being written or has failed
        replicate_version = await replicate_context.get_completed_version()
        
        if not replicate_version:
            raise UsBackupRuntimeError(f'No completed backup version found to replicate (a "latest" symlink is created by the first successful backup)')
        
        await self._context.ensure_destination()
        
        if not await self._acquire_lock():
            raise UsBackupRuntimeError(f'Replication already running')
        
        self._logger.info(f'Replication started at {run_time} (mode: {self._mode})')
        
        src = replicate_version.path
            
        try:
            await self._context.purge_removed_versions()
            latest_version = await self._context.get_latest_version()
            version = await self._context.generate_version()
        except Exception:
            await self._release_lock()
            raise

        dest = version.path
        dest_link = latest_version.path if latest_version and self._mode == 'incremental' else None
        error = None

        self._track_inconsistent_version(version)

        try:
            if self._mode == 'archive':
                await self._run_replication_archive(src, dest)
            else:
                await self._run_replication(src, dest, dest_link)
            self._untrack_inconsistent_version()
        except Exception as e:
            self._logger.exception(e)
            await self._remove_inconsistent_version(version)
            error = e
        
        # the version is marked complete before pruning, so a pruning failure never hides it from later replications
        if not error:
            try:
                await self._context.update_latest_symlink()
            except Exception as e:
                self._logger.exception(f'Failed to update latest symlink. {e}')
                error = e
        
        if not error:
            try:
                await self.apply_retention_policy()
            except Exception as e:
                self._logger.exception(f'Failed to apply retention policy. {e}')
                error = e

        await self._release_lock()

        finish_time = datetime.datetime.now()

        elapsed = finish_time - run_time
        elapsed_s = elapsed.total_seconds()

        self._logger.info(f'Replication finished at {finish_time}. Elapsed time: {elapsed_s:.2f} seconds')
        
        return ResultModel(self._context, error=error, elapsed=elapsed)
    
    async def _run_replication(self, source: PathModel, dest: PathModel, dest_link: PathModel | None = None) -> None:
        options: list[str | tuple] = [
            'archive',
            'hard-links',
            'acls',
            'xattrs',
            # holes of sparse files are kept, like in the backups being replicated
            'sparse',
            # never copied by backups, and a remote receiver would otherwise try to remove the label of the folders it creates
            ('filter', '-x security.selinux'),
            ('remote-option', '--filter=-x security.selinux'),
        ]
        
        if self._bwlimit:
            options.append(('bwlimit', str(self._bwlimit)))
        
        if dest_link:
            self._logger.info(f'Using "{dest_link}" as link-dest for replication')
            options.append(('link-dest', dest_link.path))

        # add trailing slash to source path to copy the contents of the directory instead of the directory itself
        source_trailing = source.model_copy()
        source_trailing.path = source.path.rstrip('/') + '/'

        self._logger.info(f'Replicating "{source}" to "{dest}"')
        
        stats = await FsTransfer.rsync(source_trailing, dest, options=options, reuse_ssh=True)
        self._logger.debug(stats)

    async def _run_replication_archive(self, source: PathModel, dest: PathModel) -> None:
        # sparse files, acls and user xattrs are kept, like in the other modes (extract with --acls --xattrs to restore them)
        tar = ['tar', '--sparse', '--acls', '--xattrs', '-czf', '-', '-C', source.path, '.']
        
        if self._encrypt_to:
            archive_path = dest.join('archive.tar.gz.age')
            
            self._logger.info(f'Archiving "{source}" to "{archive_path}", encrypted with age for {len(self._encrypt_to)} key(s)')
            
            await FsTransfer.stream(tar, source.host, archive_path, filters=[['age', *[arg for key in self._encrypt_to for arg in ('-r', key)]]], reuse_ssh=True)
        elif self._encrypt_password:
            archive_path = dest.join('archive.tar.gz.gpg')
            
            self._logger.info(f'Archiving "{source}" to "{archive_path}", encrypted with gpg')
            
            # the password reaches gpg through a pipe, never the command line or the environment
            password_fd, write_fd = os.pipe()
            
            try:
                os.write(write_fd, self._encrypt_password.encode('utf-8') + b'\n')
                os.close(write_fd)
                
                gpg = ['gpg', '--batch', '--quiet', '--no-symkey-cache', '--pinentry-mode', 'loopback', '--passphrase-fd', str(password_fd), '--symmetric', '--cipher-algo', 'AES256', '--output', '-']
                
                await FsTransfer.stream(tar, source.host, archive_path, filters=[gpg], pass_fds=(password_fd,), reuse_ssh=True)
            finally:
                os.close(password_fd)
        else:
            archive_path = dest.join('archive.tar.gz')
            
            self._logger.info(f'Archiving "{source}" to "{archive_path}"')
            
            await FsTransfer.stream(tar, source.host, archive_path, reuse_ssh=True)
