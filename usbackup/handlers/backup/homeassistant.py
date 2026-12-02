import json
from usbackup.handlers.backup import HandlerBaseModel, BackupHandler, BackupHandlerError

class HomeassistantHandlerModel(HandlerBaseModel):
    handler: str = 'homeassistant'

class HomeassistantHandler(BackupHandler):
    handler: str = 'homeassistant'

    async def backup(self) -> None:
        self._logger.info(f'Generating backup archive on "{self._host}"')
        
        result = await self._host.exec(['ha', 'backups', 'new', '--name', 'usbackup', '--raw-json', '--no-progress'])
        
        try:
            result = json.loads(result)
        except json.JSONDecodeError as e:
            raise BackupHandlerError(f'Failed to parse JSON: {e}')
        
        if 'result' not in result or 'data' not in result or result['result'] != 'ok':
            raise BackupHandlerError(f'Invalid backup result: {result}')
        
        slug = result['data']['slug']
        
        archive_path = f'/root/backup/{slug}.tar'

        # the archive is removed even if copying fails, instead of lingering until the process exits
        async with self._host.cleanup(['ha', 'backups', 'remove', slug]):
            self._logger.info(f'Copying "{archive_path}" from "{self._host}"')

            await self._writer.copy_file(archive_path, 'archive.tar')

        self._logger.info(f'Deleted backup archive on "{self._host}"')
