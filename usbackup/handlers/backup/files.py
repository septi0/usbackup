import os
import time
from typing import Literal
from pydantic import Field, field_validator, model_validator
from usbackup.libraries.cmd_exec import CmdExecProcessError
from usbackup.handlers.backup import HandlerBaseModel, BackupHandler

class FilesHandlerModel(HandlerBaseModel):
    handler: str = 'files'
    limit: list[str] = Field([], validate_default=True)
    exclude: list[str] = []
    bwlimit: int | None = None
    format: Literal['incremental', 'archive', 'full'] = 'incremental'
    renamed = {'mode': 'format'}

    @field_validator('limit', mode='after')
    @classmethod
    def validate_limit(cls, limit):
        # the whole / includes /proc, /sys and /dev, whose contents can't be copied
        if not limit:
            raise ValueError('limit is required: list the paths to back up (use [/] with excludes for a whole system)')
        
        relative = [path for path in limit if not os.path.isabs(path)]
        
        if relative:
            raise ValueError(f'Invalid limit paths {", ".join(relative)}. Paths must be absolute')
        
        return limit

    @model_validator(mode='after')
    @classmethod
    def validate_after(cls, values):
        # the archive is a tar stream, which nothing slows down
        if values.format == 'archive' and values.bwlimit:
            raise ValueError('"bwlimit" only applies to the incremental and full formats')
        
        return values


class FilesHandler(BackupHandler):
    handler: str = 'files'

    def __init__(self, model: FilesHandlerModel, *args, **kwargs) -> None:
        super().__init__(model, *args, **kwargs)
        
        self._src_paths: list[str] = self._gen_backup_src(model.limit)
        self._exclude: list[str] = model.exclude
        self._bwlimit: int | None = model.bwlimit
        self._format: str = model.format

    async def backup(self) -> None:
        self._logger.info(f'Using {self._format} backup format')

        if self._format == 'archive':
            await self._backup_tar()
        else:
            await self._backup_rsync(incremental=self._format == 'incremental')
    
    def _gen_backup_src(self, limit: list) -> list[str]:
        # a trailing slash copies a folder's contents
        return [src.rstrip('/') + '/' for src in limit]
    
    async def _backup_rsync(self, *, incremental: bool) -> None:
        for src in self._src_paths:
            self._logger.info(f'Copying "{src}" from "{self._host}"')
            start = time.monotonic()

            stats, warning = await self._writer.copy_tree(src, relative=True, exclude=self._exclude, bwlimit=self._bwlimit, live_source=True, incremental=incremental)

            if warning:
                self._logger.warning(f'Some files vanished during the backup: {warning.splitlines()[0]}')

            self._logger.debug(stats)
            self._logger.info(f'Finished copying "{src}" in {time.monotonic() - start:.2f} seconds')
    
    async def _backup_tar(self) -> None:
        # relative to / so tar has no leading slash to strip and warn about, which would hide the real error
        sources = [src.lstrip('/') or '.' for src in self._src_paths]
        
        # tar never matches a trailing slash, and busybox tar matches names without the leading one
        options = [f'--exclude={exclude.strip("/")}' for exclude in self._exclude]
        
        gnu_tar = await self._has_gnu_tar()
        
        # minimal systems (e.g. busybox) have a tar without these options
        if gnu_tar:
            self._logger.info('Using GNU tar, sparse files, ACLs and xattrs are kept')
            options += ['--sparse', '--acls', '--xattrs']
        else:
            self._logger.info('tar on the host is not GNU tar, sparse files, ACLs and xattrs are not kept')
        
        self._logger.info(f'Streaming archive from "{self._host}"')
        
        # gnu tar exits with 1 when a file changed while it was read (e.g. an active log), which is still archived; other tars use 1 for real errors
        warning = await self._writer.stream(['tar', *options, '-C', '/', '-czf', '-', *sources], 'archive.tar.gz', ok_codes=(1,) if gnu_tar else ())
        
        if warning:
            self._logger.warning(f'Some files changed while they were archived: {warning.splitlines()[0]}')
    
    async def _has_gnu_tar(self) -> bool:
        try:
            version = await self._host.exec(['tar', '--version'])
        except CmdExecProcessError:
            return False
        
        return 'GNU tar' in version