import os
from usbackup.services.runner import Runner
from usbackup.exceptions import UsBackupRuntimeError

__all__ = ['RestoreRunner']

class RestoreRunner(Runner):
    async def run(self, version_name: str, handler: str | None, paths: list[str], target: str) -> None:
        # a plain version could otherwise be pruned while it is copied, leaving a half restored target
        if self._context.read_lock and not await self._acquire_lock():
            raise UsBackupRuntimeError(f'A job is using "{self._context.name}" on this storage, try again when it finishes')

        try:
            version = await self._context.resolve_version(version_name)
            handler = await self._resolve_handler(version, handler)

            for path in paths:
                if not await self._context.version_contains(version, os.path.join(handler, path)):
                    raise UsBackupRuntimeError(f'"{path}" not found in the "{handler}" folder of version "{version}"')

            os.makedirs(target, mode=0o700, exist_ok=True)

            try:
                for path in paths or ['']:
                    self._logger.info(f'Restoring "{os.path.join(handler, path)}" of version "{version}" to "{target}"')
                    await self._context.restore(version, handler, path, target)
            except UsBackupRuntimeError:
                raise
            except Exception as e:
                raise UsBackupRuntimeError(f'Restore failed, "{target}" may be incomplete: {e}') from e

            # rsync gives the target the mode of the copied folder, restored data stays as private as the backups
            os.chmod(target, 0o700)

            self._logger.info(f'Restored version "{version}" to "{target}"')
        finally:
            await self._release_lock()
