import datetime
from usbackup.models.result import ResultModel
from usbackup.models.version import BackupVersionModel
from usbackup.services.runner import Runner
from usbackup.services.source_host import SourceHost
from usbackup.exceptions import UsBackupRuntimeError
from usbackup.handlers import handler_factory

__all__ = ['BackupRunner']

class BackupRunner(Runner):
    async def run(self) -> ResultModel:
        await self._context.ensure_destination()
        
        if not await self._acquire_lock():
            raise UsBackupRuntimeError('Backup already running')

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
            files = await self._run_backup_handlers(version, latest_version)
            await self._write_checksums(version, latest_version, files)
            self._untrack_inconsistent_version()
        except Exception as e:
            self._logger.exception(e)
            await self._remove_inconsistent_version(version)
            error = e
        
        return await self._finish('Backup', version, run_time, error)
    
    async def _run_backup_handlers(self, version: BackupVersionModel, previous: BackupVersionModel | None) -> dict[str, bool]:
        """
        Run the handlers of the source. Returns the files they wrote (see VersionWriter.files).
        """
        # handlers work on the source host through it and write only through their writer
        host = SourceHost(self._context.host, cleanup=self._cleanup)
        files = {}

        for handler_model in self._context.handlers:
            handler_logger = self._logger.getChild(handler_model.handler)
            writer = self._context.writer(version, handler_model, previous, logger=handler_logger)
            await writer.prepare()

            handler = handler_factory('backup', handler_model.handler, handler_model, host, logger=handler_logger, writer=writer)
            
            self._logger.info(f'Performing backup via "{handler.handler}" handler')
            await handler.backup()
            files.update(writer.files)

        return files

    async def _write_checksums(self, version: BackupVersionModel, previous: BackupVersionModel | None, files: dict[str, bool]) -> None:
        try:
            await self._context.write_checksums(version, previous, files)
        except Exception as e:
            # the data matters more than its checksums, the version is only not verifiable
            self._logger.warning(f'Failed to write the checksums, version "{version}" can\'t be verified. {e}')

