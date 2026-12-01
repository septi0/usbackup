from usbackup.handlers.backup import HandlerBaseModel, BackupHandler

class ZfsDatasetsHandlerModel(HandlerBaseModel):
    handler: str = 'zfs_datasets'
    limit: list[str] = []
    exclude: list[str] = []
    compressed: bool = True

class ZfsDatasetsHandler(BackupHandler):
    handler: str = 'zfs_datasets'

    def __init__(self, model: ZfsDatasetsHandlerModel, *args, **kwargs) -> None:
        super().__init__(model, *args, **kwargs)

        self._limit: list[str] = model.limit
        self._exclude: list[str] = model.exclude
        self._compressed: bool = model.compressed

    @classmethod
    def item_file(cls, item: str) -> str:
        # a file name can't hold a /, so rpool/data and rpool_data name the same file
        return item.replace('/', '_')

    @classmethod
    def file_item(cls, name: str) -> str | None:
        return name.removesuffix('.zfs') if name.endswith('.zfs') else None

    async def backup(self) -> None:
        self._logger.info(f'Fetching datasets from "{self._host}"')

        exec_ret = await self._host.exec(["zfs", "list", "-H", "-o", "name"])

        datasets = [line.strip() for line in exec_ret.splitlines() if line.strip()]

        for dataset in self._select(datasets, self._limit, self._exclude, 'datasets'):
            zfs_snapshot_name = f'{dataset}@backup-{self._id}'
            file_name = self.item_file(dataset) + '.zfs'

            self._logger.info(f'Creating snapshot "{zfs_snapshot_name}" on "{self._host}"')

            await self._host.exec(['zfs', 'snapshot', zfs_snapshot_name])

            # the snapshot is destroyed even if streaming fails, instead of lingering until the process exits
            async with self._host.cleanup(['zfs', 'destroy', zfs_snapshot_name]):
                self._logger.info(f'Streaming snapshot "{zfs_snapshot_name}" from "{self._host}"')

                # blocks are sent as they are stored (large, embedded and compressed), so the stream is smaller and nothing is decompressed on the host
                await self._writer.stream(['zfs', 'send', *(['-L', '-e', '-c'] if self._compressed else []), zfs_snapshot_name], file_name)

            self._logger.info(f'Deleted snapshot "{zfs_snapshot_name}" on "{self._host}"')
