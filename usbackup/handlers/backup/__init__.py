import logging
import uuid
from abc import ABC, abstractmethod
from usbackup.models.handler_base import HandlerBaseModel
from usbackup.libraries.stream_transform import StreamTransform
from usbackup.services.source_host import SourceHost
from usbackup.services.version_writer import VersionWriter

__all__ = ['BackupHandler', 'BackupHandlerError']

class BackupHandler(ABC):
    handler: str | None = None
    # the stream transforms the handler asks its writer for by name, also used to undo them on restore
    transforms: dict[str, type[StreamTransform]] = {}

    def __init__(self, model: HandlerBaseModel, host: SourceHost, *, logger: logging.Logger, writer: VersionWriter):
        # the source host, where the handler runs its commands and cleans up what it creates
        self._host: SourceHost = host
        # the only way the handler stores data, in its format
        self._writer: VersionWriter = writer

        self._logger: logging.Logger = logger

        self._id: str = str(uuid.uuid4())

    @classmethod
    def item_file(cls, item: str) -> str:
        """
        The file name, without its extension, an item (e.g. a VM) is stored under. Also accepts what file_item() returns.
        """
        return item

    @classmethod
    def file_item(cls, name: str) -> str | None:
        """
        The item a stored file holds, as the user names it, or None for files that aren't items.
        """
        return None

    def _select(self, items: list, limit: list, exclude: list, what: str) -> list:
        """
        The items found on the host that limit (all when empty) and exclude leave, logged as what (e.g. "VMs").
        """
        # e.g. a deleted or renamed VM, the others are still backed up
        missing = [item for item in limit if item not in items]

        if missing:
            self._logger.warning(f'limit names {what} not found on "{self._host}": {", ".join(str(item) for item in missing)}')

        if not items:
            self._logger.info(f'No {what} found on "{self._host}"')
            return []

        selected = [item for item in items if (not limit or item in limit) and item not in exclude]

        if selected:
            self._logger.info(f'Backing up {what} "{selected}"')
        else:
            self._logger.info(f'No {what} left to backup after limit/exclude filters')

        return selected

    @abstractmethod
    async def backup(self) -> None:
        """
        Back up the handler's data from the source host through the writer.
        """

class BackupHandlerError(Exception):
    pass
