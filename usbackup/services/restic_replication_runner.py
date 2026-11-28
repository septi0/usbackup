import datetime
from usbackup.models.result import ResultModel
from usbackup.services.runner import Runner
from usbackup.services.context import ContextService
from usbackup.services.restic_context import ResticContextService
from usbackup.exceptions import UsBackupRuntimeError

__all__ = ['ResticReplicationRunner']

class ResticReplicationRunner(Runner):
    _context: ResticContextService

    async def run(self, replicate_context: ContextService) -> ResultModel:
        run_time = datetime.datetime.now()

        # only a completed version is replicated, never one that is still being written or has failed
        replicate_version = await replicate_context.get_completed_version()

        if not replicate_version:
            raise UsBackupRuntimeError(f'No completed backup version found to replicate (a "latest" symlink is created by the first successful backup)')

        if not await self._acquire_lock():
            raise UsBackupRuntimeError(f'Replication already running')

        self._logger.info(f'Replication started at {run_time}')

        error = None

        try:
            # the same version is never copied twice, e.g. when a removable disk is synced again before the next backup
            if await self._context.get_version(replicate_version.version):
                self._logger.info(f'Version "{replicate_version}" is already replicated')
            else:
                self._logger.info(f'Replicating "{replicate_version.path}" to restic repository "{self._context.destination}"')

                # a snapshot is saved completely or not at all, so a failed run leaves nothing behind
                summary = await self._context.restic.backup(replicate_version.path, self._context.name, replicate_version.date)

                self._logger.info(f'Snapshot {summary.get("snapshot_id", "")[:8]} saved: {summary.get("files_new", 0)} new and {summary.get("files_changed", 0)} changed files, {summary.get("data_added", 0) / 1048576:.1f} MiB added')
        except Exception as e:
            self._logger.exception(e)
            error = e

        await self._release_lock()

        finish_time = datetime.datetime.now()
        elapsed = finish_time - run_time

        self._logger.info(f'Replication finished at {finish_time}. Elapsed time: {elapsed.total_seconds():.2f} seconds')

        return ResultModel(self._context, error=error, elapsed=elapsed)
