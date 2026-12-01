import logging
import datetime
from usbackup.libraries.cleanup_queue import CleanupQueue
from usbackup.models.retention_policy import RetentionPolicyModel
from usbackup.models.result import ResultModel
from usbackup.services.runner import Runner
from usbackup.services.context import ContextService
from usbackup.exceptions import UsBackupRuntimeError

__all__ = ['ReplicationRunner']

class ReplicationRunner(Runner):
    def __init__(self, context: ContextService, retention_policy: RetentionPolicyModel | None, *, bwlimit: int | None = None, cleanup: CleanupQueue, logger: logging.Logger) -> None:
        super().__init__(context, retention_policy, cleanup=cleanup, logger=logger)
        self._bwlimit: int | None = bwlimit

    async def run(self, replicate_context: ContextService) -> ResultModel:
        run_time = datetime.datetime.now()

        # only a completed version is replicated, never one that is still being written or has failed
        replicate_version = await replicate_context.get_completed_version()

        if not replicate_version:
            raise UsBackupRuntimeError(f'No completed backup version found to replicate (a "latest" symlink is created by the first successful backup)')

        await self._context.ensure_destination()

        if not await self._acquire_lock():
            raise UsBackupRuntimeError(f'Replication already running')

        self._logger.info(f'Replication started at {run_time}')

        try:
            await self._context.prepare_destination()

            # the same version is never copied twice, e.g. when a removable disk is synced again before the next backup
            if await self._context.get_version(replicate_version.version):
                self._logger.info(f'Version "{replicate_version}" is already replicated')
                await self._release_lock()
                return ResultModel(self._context, elapsed=datetime.datetime.now() - run_time)

            previous = await self._context.get_latest_version()
            # a replica is named after the version it copies, so a version has the same name on every storage
            version = await self._context.new_version(replicate_version.date)
        except Exception:
            await self._release_lock()
            raise

        error = None

        if not self._context.atomic_versions:
            self._track_inconsistent_version(version)

        try:
            await self._context.write_version(version, replicate_version.path, previous, bwlimit=self._bwlimit, snapshots=replicate_context.handler_snapshots)

            if not self._context.atomic_versions:
                self._untrack_inconsistent_version()
        except Exception as e:
            self._logger.exception(e)

            if not self._context.atomic_versions:
                await self._remove_inconsistent_version(version)

            error = e

        # the version is marked complete before pruning, so a pruning failure never hides it from later replications
        if not error:
            try:
                await self._context.mark_complete()
            except Exception as e:
                self._logger.exception(f'Failed to mark version "{version}" as complete. {e}')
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

        self._logger.info(f'Replication finished at {finish_time}. Elapsed time: {elapsed_s:.2f} seconds')

        return ResultModel(self._context, error=error, elapsed=elapsed)
