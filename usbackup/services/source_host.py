import uuid
import contextlib
from typing import AsyncIterator
from usbackup.libraries.cmd_exec import CmdExec
from usbackup.libraries.cleanup_queue import CleanupQueue
from usbackup.models.host import HostModel

__all__ = ['SourceHost']

class SourceHost:
    """
    The host a backup handler works on: runs its commands there and cleans up what it creates there.
    """
    def __init__(self, host: HostModel, *, cleanup: CleanupQueue) -> None:
        self._host: HostModel = host
        self._cleanup: CleanupQueue = cleanup

    def __str__(self) -> str:
        return str(self._host)

    async def exec(self, cmd: list) -> str:
        """
        Run cmd on the host and return its output.
        """
        return await CmdExec.exec(cmd, host=self._host)

    @contextlib.asynccontextmanager
    async def cleanup(self, cmd: list) -> AsyncIterator[None]:
        """
        Run cmd on the host when the block ends, for any reason, or at the next start after a crash.
        """
        id = f'host_cleanup_{uuid.uuid4()}'

        # queued first, so a crash inside the block still runs it at the next start
        self._cleanup.push(id, 'exec', cmd=cmd, host=self._host.model_dump())

        try:
            yield
        finally:
            await self._cleanup.consume(id)
