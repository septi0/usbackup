from usbackup.libraries.fs import Entry
from usbackup.services.runner import Runner
from usbackup.exceptions import UsBackupRuntimeError

__all__ = ['LsRunner']

class LsRunner(Runner):
    async def run(self, version_name: str, handler: str | None, path: str) -> list[Entry]:
        """
        What path inside the handler folder of the version directly contains. Without a handler, a version with several lists them.
        """
        version = await self._context.resolve_version(version_name)
        handlers = await self._context.get_handlers(version)

        # no lock, listing never changes anything, like a mount
        if not handler and len(handlers) > 1:
            if path:
                raise UsBackupRuntimeError(f'--handler is required with --path, version "{version}" has: {", ".join(handlers)}')

            return [Entry(name, 'd', 0) for name in sorted(handlers)]

        handler = await self._resolve_handler(version, handler)
        entries = []

        for resolved in await self._resolve_paths(version, handler, [path] if path else []) or ['']:
            entries += await self._context.entries(version, handler, resolved)

        return entries
