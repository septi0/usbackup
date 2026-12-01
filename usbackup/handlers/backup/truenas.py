from usbackup.handlers.backup import HandlerBaseModel, BackupHandler

class TruenasHandlerModel(HandlerBaseModel):
    handler: str = 'truenas'

class TruenasHandler(BackupHandler):
    handler: str = 'truenas'
    
    def __init__(self, model: TruenasHandlerModel, *args, **kwargs) -> None:
        super().__init__(model, *args, **kwargs)

    async def backup(self) -> None:
        self._logger.info(f'Copying config files from "{self._host}"')

        # copied with owners, modes and times
        await self._writer.copy_tree('/data/freenas-v1.db')
        await self._writer.copy_tree('/data/pwenc_secret')
