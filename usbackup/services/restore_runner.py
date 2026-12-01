import os
from usbackup.models.version import BackupVersionModel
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
            paths = await self._resolve_paths(version, handler, paths)

            if target == '-':
                return await self._restore_to_stdout(version, handler, paths)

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

    async def _restore_to_stdout(self, version: BackupVersionModel, handler: str, paths: list[str]) -> None:
        path = await self._single_file(version, handler, paths)

        self._logger.info(f'Restoring "{os.path.join(handler, path)}" of version "{version}" to stdout')

        try:
            await self._context.restore(version, handler, path, '-')
        except UsBackupRuntimeError:
            raise
        except Exception as e:
            raise UsBackupRuntimeError(f'Restore failed, the output is incomplete: {e}') from e

        self._logger.info(f'Restored "{os.path.join(handler, path)}" of version "{version}" to stdout')

    async def _single_file(self, version: BackupVersionModel, handler: str, paths: list[str]) -> str:
        # stdout carries one stream, so exactly one file, never a folder
        if len(paths) > 1:
            raise UsBackupRuntimeError(f'--target - sends one file, the paths name {len(paths)}: {", ".join(paths)}')

        if not paths:
            entries = await self._context.entries(version, handler, '')

            if len(entries) == 1 and entries[0].type == 'f':
                return entries[0].name

            raise UsBackupRuntimeError(f'--target - sends one file, add --path with one of: {self._choices(handler, entries)}')

        folder, name = os.path.split(paths[0])
        entry = next((entry for entry in await self._context.entries(version, handler, folder) if entry.name == name), None)

        if not entry or entry.type != 'f':
            raise UsBackupRuntimeError(f'--target - sends one file, "{paths[0]}" is not a file')

        return paths[0]
