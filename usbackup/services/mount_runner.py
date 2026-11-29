from usbackup.services.runner import Runner

__all__ = ['MountRunner']

class MountRunner(Runner):
    async def run(self, version_name: str, handler: str | None, mountpoint: str) -> None:
        version = await self._context.resolve_version(version_name)
        handler = await self._resolve_handler(version, handler)

        # no lock, so a mount left open never makes a backup skip its source
        mounted = await self._context.mount(version, handler, mountpoint, self._cleanup)

        self._logger.info(f'Version "{version}" ({handler}) is mounted read-only at "{mountpoint}", press Ctrl-C to unmount')

        await mounted
