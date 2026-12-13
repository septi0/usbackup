import os
from usbackup.libraries.snapshot_repository import SnapshotRepository, RepositoryMissingError, Snapshot
from usbackup.libraries.restic import Restic
from usbackup.models.path import PathModel

__all__ = ['backends', 'open_repository']

# the backends that can hold each storage format, the first one creates new repositories
backends: dict[str, list[type[SnapshotRepository]]] = {
    'deduplicated': [Restic],
}

async def open_repository(format: str, container: PathModel, password: str | None, source: str) -> tuple[SnapshotRepository, list[Snapshot] | None]:
    """
    The repository of source in container/repositories/, of the first backend that finds its own there, otherwise of the default backend.
    Returns it and its snapshots, None if it doesn't exist yet, a source stays on the backend it started with.
    """
    candidates = [backend(container.join(os.path.join('repositories', backend.name)), password, source) for backend in backends[format]]

    for repository in candidates:
        # listing the snapshots also tells whether the repository exists, in one call
        try:
            return repository, await repository.snapshots()
        except RepositoryMissingError:
            continue

    return candidates[0], None
