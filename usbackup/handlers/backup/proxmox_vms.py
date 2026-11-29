from typing import Literal
from pydantic import Field, model_validator
from usbackup.libraries.cmd_exec import CmdExec
from usbackup.libraries.fs_transfer import FsTransfer
from usbackup.models.path import PathModel
from usbackup.handlers.backup import HandlerBaseModel, BackupHandler, BackupHandlerError

class ProxmoxVmsHandlerModel(HandlerBaseModel):
    handler: str = 'proxmox_vms'
    limit: list[int] = []
    exclude: list[int] = []
    bwlimit: int | None = None
    mode: Literal['snapshot', 'suspend', 'stop'] = 'snapshot'
    compress: Literal['zstd', 'gzip', 'lzo', 'none'] = 'zstd'
    zstd_threads: int = Field(0, ge=0)

    @model_validator(mode='after')
    @classmethod
    def validate_after(cls, values):
        # it has a default, so only a value set in the config can be a mistake
        if 'zstd_threads' in values.model_fields_set and values.compress != 'zstd':
            raise ValueError('"zstd_threads" only applies with "compress: zstd"')

        return values

class ProxmoxVmsHandler(BackupHandler):
    handler: str = 'proxmox_vms'
    
    def __init__(self, model: ProxmoxVmsHandlerModel, *args, **kwargs) -> None:
        super().__init__(model, *args, **kwargs)
        
        self._limit: list[int] = model.limit
        self._exclude: list[int] = model.exclude
        self._bwlimit: int | None = model.bwlimit
        self._mode: str = model.mode
        self._compress: str = model.compress
        self._zstd_threads: int = model.zstd_threads

        self._compression_types = {
            'zstd': 'vma.zst',
            'gzip': 'vma.gz',
            'lzo': 'vma.lzo',
            'none': 'vma',
        }

    async def backup(self, dest: PathModel, dest_link: PathModel | None) -> None:
        self._logger.info(f'Fetching VM list from "{self._host}"')
        
        try:
            exec_ret = await CmdExec.exec(['qm', 'list'], host=self._host)
        except Exception as e:
            raise BackupHandlerError(f'Failed to fetch VM list: {e}', 1001)
        
        vms = [int(line.split()[0]) for line in exec_ret.splitlines()[1:] if line.strip()]
        
        if not vms:
            self._logger.info(f'No VMs found on "{self._host}"')
            return
        
        # Filter VMs based on limit/exclude lists
        if self._limit:
            vms = [vm for vm in vms if int(vm) in self._limit]
            
        if self._exclude:
            vms = [vm for vm in vms if int(vm) not in self._exclude]
            
        if not vms:
            self._logger.info(f'No VMs left to backup after limit/exclude filters')
            return
        
        self._logger.info(f'Backing up VMs "{vms}"')
        
        for vm in vms:
            await self._backup_vm(vm, dest)
            
    async def _backup_vm(self, vm: int, dest: PathModel) -> None:
        cmd_options = [
            ('mode', self._mode),
            ('compress', self._compress),
            ('notification-mode', 'legacy-sendmail'),
            # ('notification-policy', 'never'),
            'stdout',
            'quiet',
        ]
        
        if self._bwlimit:
            cmd_options.append(('bwlimit', str(self._bwlimit)))
        
        # vzdump compresses with a single thread unless told otherwise, 0 uses half of the host cores
        if self._compress == 'zstd':
            cmd_options.append(('zstd', str(self._zstd_threads)))
        
        cmd_options = CmdExec.parse_cmd_options(cmd_options)
        file_name = f'vzdump-qemu-{vm}.{self._compression_types[self._compress]}'

        self._logger.info(f'Streaming vzdump for VM {vm} from "{self._host}" to "{dest.path}"')
        
        await FsTransfer.stream(['vzdump', str(vm), *cmd_options], self._host, dest.join(file_name))