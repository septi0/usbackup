import os
import datetime
from typing import Literal
from pydantic import Field, field_validator
from usbackup.libraries.cmd_exec import CmdExec, CmdExecProcessError
from usbackup.libraries.fs_transfer import FsTransfer
from usbackup.models.path import PathModel
from usbackup.models.host import HostModel
from usbackup.handlers.backup import HandlerBaseModel, BackupHandler, BackupHandlerError

class FilesHandlerModel(HandlerBaseModel):
    handler: str = 'files'
    limit: list[str] = Field([], validate_default=True)
    exclude: list[str] = []
    bwlimit: int | None = None
    mode: Literal['incremental', 'archive', 'full'] = 'incremental'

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


class FilesHandler(BackupHandler):
    handler: str = 'files'
    # rsync exit code for source files that vanished during the transfer
    _rsync_vanished: int = 24
    
    def __init__(self, model: FilesHandlerModel, *args, **kwargs) -> None:
        super().__init__(model, *args, **kwargs)
        
        self._src_paths: list[PathModel] = self._gen_backup_src(model.limit, self._host)
        self._exclude: list[str] = model.exclude
        self._bwlimit: int | None = model.bwlimit
        self._mode: str = model.mode

    async def backup(self, dest: PathModel, dest_link: PathModel | None = None) -> None:
        if self._mode == 'incremental':
            self._logger.info('Using incremental backup mode')

            await self._backup_rsync(dest, dest_link)
        elif self._mode == 'full':
            self._logger.info(f'Using full backup mode')

            await self._backup_rsync(dest, None)
        elif self._mode == 'archive':
            self._logger.info(f'Using archive backup mode')
            
            await self._backup_tar(dest)
        else:
            raise BackupHandlerError('Invalid backup mode', 1030)
    
    def _gen_backup_src(self, limit: list, host: HostModel) -> list[PathModel]:
        src_paths = []

        for src in limit:
            # make sure paths end with a slash
            if not src.endswith('/'):
                src += '/'

            src_paths.append(PathModel(path=src, host=host))

        return src_paths
    
    async def _backup_rsync(self, dest: PathModel, dest_link: PathModel | None = None) -> None:
        for src in self._src_paths:
            options: list[str | tuple] = [
                'archive',
                'hard-links',
                'acls',
                'xattrs',
                'relative',
                # holes of sparse files (e.g. disk images) are kept instead of being written out as zeros
                'sparse',
                # selinux labels belong to the source host, and a backup server often can't set them (e.g. in a container)
                ('filter', '-x security.selinux'),
                # any xattr filter turns off rsync's default of skipping system.*, which holds e.g. TrueNAS NFSv4 ACLs a Linux backup server can't store
                ('filter', '-x system.*'),
            ]

            if self._exclude:
                for exclude in self._exclude:
                    options.append(('exclude', exclude))

            if self._bwlimit:
                options.append(('bwlimit', str(self._bwlimit)))

            if dest_link:
                options.append(('link-dest', dest_link.path))

            self._logger.info(f'Copying "{src}" to "{dest.path}"')
            start_time = datetime.datetime.now()
            
            try:
                stats = await FsTransfer.rsync(src, dest, options=options)
            except CmdExecProcessError as e:
                # files deleted while being copied (e.g. rotated logs) just aren't in the version, nothing is missing
                if e.code != self._rsync_vanished:
                    raise
                
                self._logger.warning(f'Some files vanished during the backup: {str(e).splitlines()[0]}')
                stats = str(e)
            
            self._logger.debug(stats)
            
            end_time = datetime.datetime.now()
            elapsed_time = end_time - start_time
            elapsed_time_s = elapsed_time.total_seconds()
            
            self._logger.info(f'Finished copying "{src}" in {elapsed_time_s:.2f} seconds')
    
    async def _backup_tar(self, dest: PathModel) -> None:
        sources = []

        # relative to / so tar has no leading slash to strip and warn about, which would hide the real error
        for src in self._src_paths:
            sources.append(src.path.lstrip('/') or '.')
        
        # tar never matches a trailing slash, and busybox tar matches names without the leading one
        options = [f'--exclude={exclude.strip("/")}' for exclude in self._exclude]
        
        gnu_tar = await self._has_gnu_tar()
        
        # minimal systems (e.g. busybox) have a tar without these options
        if gnu_tar:
            self._logger.info('Using GNU tar, sparse files, ACLs and xattrs are kept')
            options += ['--sparse', '--acls', '--xattrs']
        else:
            self._logger.info('tar on the host is not GNU tar, sparse files, ACLs and xattrs are not kept')
        
        self._logger.info(f'Streaming archive from "{self._host}" to "{dest.path}"')
        
        # gnu tar exits with 1 when a file changed while it was read (e.g. an active log), which is still archived; other tars use 1 for real errors
        warning = await FsTransfer.stream(['tar', *options, '-C', '/', '-czf', '-', *sources], self._host, dest.join('archive.tar.gz'), ok_codes=(1,) if gnu_tar else ())
        
        if warning:
            self._logger.warning(f'Some files changed while they were archived: {warning.splitlines()[0]}')
    
    async def _has_gnu_tar(self) -> bool:
        try:
            version = await CmdExec.exec(['tar', '--version'], host=self._host)
        except CmdExecProcessError:
            return False
        
        return 'GNU tar' in version