import datetime
from usbackup.models.result import ResultModel
from usbackup.services.runner import Runner
from usbackup.exceptions import UsBackupRuntimeError

__all__ = ['VerifyRunner']

class VerifyRunner(Runner):
    async def run(self, part: int, parts: int, *, bwlimit: int | None = None) -> ResultModel:
        """
        Read back the source's versions and check them: all data, or the part-th of parts (from 1).
        """
        run_time = datetime.datetime.now()

        if not await self._context.destination_exists():
            raise UsBackupRuntimeError('No versions on this storage to verify')

        # a version can't be pruned or written while it is read
        if not await self._acquire_lock():
            raise UsBackupRuntimeError('Backup already running')

        self._logger.info(f'Verify of {"all data" if parts == 1 else f"part {part} of {parts}"} started at {run_time}')

        try:
            await self._context.verify(part, parts, bwlimit=bwlimit)
        finally:
            await self._release_lock()

        elapsed = datetime.datetime.now() - run_time
        self._logger.info(f'Verify finished. Elapsed time: {elapsed.total_seconds():.2f} seconds')

        return ResultModel(self._context, elapsed=elapsed)
