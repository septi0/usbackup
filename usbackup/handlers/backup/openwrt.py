from usbackup.handlers.backup import HandlerBaseModel, BackupHandler

class OpenwrtHandlerModel(HandlerBaseModel):
    handler: str = 'openwrt'

class OpenwrtHandler(BackupHandler):
    handler: str = 'openwrt'
    
    def __init__(self, model: OpenwrtHandlerModel, *args, **kwargs) -> None:
        super().__init__(model, *args, **kwargs)

    async def backup(self) -> None:
        archive_path = '/tmp/archive.tar.gz'

        self._logger.info(f'Generating backup archive "{archive_path}" on "{self._host}"')

        await self._host.exec(['sysupgrade', '-b', archive_path])

        # the archive is removed even if copying fails, instead of lingering until the process exits
        async with self._host.cleanup(['rm', archive_path]):
            self._logger.info(f'Copying "{archive_path}" from "{self._host}"')

            await self._writer.copy_file(archive_path, 'archive.tar.gz')

        self._logger.info(f'Deleted backup archive on "{self._host}"')
