import re
from typing import Literal
from usbackup.handlers.backup import HandlerBaseModel, BackupHandler

class ZfsDatasetsHandlerModel(HandlerBaseModel):
    handler: str = 'zfs_datasets'
    limit: list[str] = []
    exclude: list[str] = []
    compressed: bool = True
    format: Literal['full', 'incremental'] = 'full'

class ZfsDatasetsHandler(BackupHandler):
    handler: str = 'zfs_datasets'
    # a chain starts over with a full stream after this many parts, so a restore never needs more
    _chain_length: int = 30

    def __init__(self, model: ZfsDatasetsHandlerModel, *args, **kwargs) -> None:
        super().__init__(model, *args, **kwargs)

        self._limit: list[str] = model.limit
        self._exclude: list[str] = model.exclude
        self._compressed: bool = model.compressed
        self._format: str = model.format

    @classmethod
    def item_file(cls, item: str) -> str:
        # a file name can't hold a /, so rpool/data and rpool_data name the same file
        return item.replace('/', '_')

    @classmethod
    def file_item(cls, name: str) -> str | None:
        # a full stream, or a part of an incremental chain
        match = re.fullmatch(r'(.+?)(\.\d{3})?\.zfs', name)

        return match.group(1) if match else None

    async def backup(self) -> None:
        self._logger.info(f'Fetching datasets from "{self._host}"')

        exec_ret = await self._host.exec(["zfs", "list", "-H", "-o", "name"])

        datasets = [line.strip() for line in exec_ret.splitlines() if line.strip()]

        self._logger.info(f'Using {self._format} backup format')

        for dataset in self._select(datasets, self._limit, self._exclude, 'datasets'):
            if self._format == 'incremental':
                await self._backup_incremental(dataset)
            else:
                await self._send(dataset, f'{dataset}@usbackup-full-{self._writer.id}-{self._writer.version}', self.item_file(dataset) + '.zfs')

    async def _backup_incremental(self, dataset: str) -> None:
        # named after the handler and version, so a chain only ever uses and removes its own
        prefix = f'usbackup-incremental-{self._writer.id}-'
        bookmark = f'{dataset}#{prefix}{self._writer.version}'
        base = f'{dataset}#{prefix}{self._writer.previous_version}' if self._writer.previous_version else None
        part = re.compile(rf'{re.escape(self.item_file(dataset))}\.\d{{3}}\.zfs')
        parts = [name for name in await self._writer.previous_files() if part.fullmatch(name)]
        bookmarks = (await self._host.exec(['zfs', 'list', '-H', '-t', 'bookmark', '-o', 'name', dataset])).splitlines()

        if not parts:
            reason = 'the previous version has no chain'
        elif len(parts) >= self._chain_length:
            reason = f'the chain has {len(parts)} parts'
        elif base not in bookmarks:
            reason = f'bookmark "{base}" of the previous version not found'
        else:
            reason = None

        if reason:
            self._logger.info(f'Starting a new chain for "{dataset}": {reason}')
            base = None
            parts = []

        for name in parts:
            await self._writer.unchanged(name)

        await self._send(dataset, f'{dataset}@{prefix}{self._writer.version}', f'{self.item_file(dataset)}.{len(parts):03d}.zfs', base=base, bookmark=bookmark)

        # the bookmark sent from stays too, so a run failing after this one can still continue the chain
        for name in bookmarks:
            if name.startswith(f'{dataset}#{prefix}') and name not in (base, bookmark):
                await self._host.exec(['zfs', 'destroy', name])

    async def _send(self, dataset: str, snapshot: str, file_name: str, *, base: str | None = None, bookmark: str | None = None) -> None:
        self._logger.info(f'Creating snapshot "{snapshot}" on "{self._host}"')

        await self._host.exec(['zfs', 'snapshot', snapshot])

        # the snapshot is destroyed even if streaming fails, instead of lingering until the process exits
        async with self._host.cleanup(['zfs', 'destroy', snapshot]):
            self._logger.info(f'Streaming snapshot "{snapshot}"' + (f' changed since "{base}"' if base else '') + f' from "{self._host}"')

            # blocks are sent as they are stored (large, embedded and compressed), so the stream is smaller and nothing is decompressed on the host
            await self._writer.stream(['zfs', 'send', *(['-L', '-e', '-c'] if self._compressed else []), *(['-i', base] if base else []), snapshot], file_name)

            # the next run sends what changed since this one
            if bookmark:
                await self._host.exec(['zfs', 'bookmark', snapshot, bookmark])

        self._logger.info(f'Deleted snapshot "{snapshot}" on "{self._host}"')
