import logging
from usbackup.models.source import SourceModel
from usbackup.models.storage import StorageModel
from usbackup.services.context import ContextService
from usbackup.services.plain_context import PlainContextService
from usbackup.services.deduplicated_context import DeduplicatedContextService

__all__ = ['context_factory']

# the context of each storage format
contexts: dict[str, type[ContextService]] = {
    'plain': PlainContextService,
    'deduplicated': DeduplicatedContextService,
}

def context_factory(source: SourceModel, storage: StorageModel, *, logger: logging.Logger) -> ContextService:
    return contexts[storage.format](source, storage, logger=logger)
