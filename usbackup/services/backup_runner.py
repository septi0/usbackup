import logging
import datetime
from usbackup.libraries.cleanup_queue import CleanupQueue
from usbackup.models.retention_policy import RetentionPolicyModel
from usbackup.models.result import ResultModel
from usbackup.models.version import BackupVersionModel
from usbackup.services.runner import Runner
from usbackup.services.context import ContextService
from usbackup.services.source_host import SourceHost
from usbackup.exceptions import UsBackupRuntimeError
from usbackup.handlers import handler_factory

__all__ = ['Runner']

class BackupRunner(Runner):
    def __init__(self, context: ContextService, retention_policy: RetentionPolicyModel | None, *, cleanup: CleanupQueue, logger: logging.Logger) -> None:
        super().__init__(context, retention_policy, cleanup=cleanup, logger=logger)
        
    async def run(self) -> ResultModel:
        await self._context.ensure_destination()
        
        if not await self._acquire_lock():
            raise UsBackupRuntimeError(f'Backup already running')

        run_time = datetime.datetime.now()
        
        self._logger.info(f'Backup started at {run_time}')
        
        try:
            await self._context.prepare_destination()
            latest_version = await self._context.get_latest_version()
            version = await self._context.new_version(run_time)
        except Exception:
            await self._release_lock()
            raise
        
        error = None

        self._track_inconsistent_version(version)

        try:
            await self._run_backup_handlers(version, latest_version)
            self._untrack_inconsistent_version()
        except Exception as e:
            self._logger.exception(e)
            await self._remove_inconsistent_version(version)
            error = e
        
        # the version is marked complete before pruning, so a pruning failure never hides it from replication
        if not error:
            try:
                await self._context.mark_complete()
            except Exception as e:
                self._logger.exception(f'Failed to update latest symlink. {e}')
                error = e
        
        if not error:
            try:
                await self.apply_retention_policy()
            except Exception as e:
                self._logger.exception(f'Failed to apply retention policy. {e}')
                error = e

        if not error:
            try:
                await self._context.maintain()
            except Exception as e:
                self._logger.exception(f'Failed to maintain the destination. {e}')
                error = e

        await self._release_lock()

        finish_time = datetime.datetime.now()
 
        elapsed = finish_time - run_time
        elapsed_s = elapsed.total_seconds()

        self._logger.info(f'Backup finished at {finish_time}. Elapsed time: {elapsed_s:.2f} seconds')
        
        return ResultModel(self._context, error=error, elapsed=elapsed)
    
    async def _run_backup_handlers(self, version: BackupVersionModel, previous: BackupVersionModel | None) -> None:
        # handlers work on the source host through it and write only through their writer
        host = SourceHost(self._context.host, cleanup=self._cleanup)

        for handler_model in self._context.handlers:
            handler_logger = self._logger.getChild(handler_model.handler)
            writer = self._context.writer(version, handler_model, previous, logger=handler_logger)
            await writer.prepare()

            handler = handler_factory('backup', handler_model.handler, handler_model, host, logger=handler_logger, writer=writer)
            
            self._logger.info(f'Performing backup via "{handler.handler}" handler')
            await handler.backup()

