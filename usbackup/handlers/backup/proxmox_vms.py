import re
import struct
import hashlib
from typing import Literal
from pydantic import Field, model_validator
from usbackup.libraries.cmd_exec import CmdExec, CmdExecProcessError
from usbackup.libraries.stream_transform import StreamTransform, StreamTransformError
from usbackup.handlers.backup import HandlerBaseModel, BackupHandler, BackupHandlerError

class ProxmoxVmsHandlerModel(HandlerBaseModel):
    handler: str = 'proxmox_vms'
    limit: list[int] = []
    exclude: list[int] = []
    bwlimit: int | None = None
    mode: Literal['snapshot', 'suspend', 'stop'] = 'snapshot'
    compress: Literal['zstd', 'gzip', 'lzo', 'none'] = 'zstd'
    zstd_threads: int = Field(0, ge=0)
    format: Literal['full', 'deduplicated'] = 'full'
    # proxmox storage for vzdump's fleecing images, off when not set
    fleecing: str | None = Field(None, pattern=r'^[A-Za-z][A-Za-z0-9._-]*$')

    @model_validator(mode='after')
    @classmethod
    def validate_after(cls, values):
        # a compressed dump changes completely with every change, so a deduplicated one is never compressed
        if values.format == 'deduplicated':
            for option in ('compress', 'zstd_threads'):
                if option in values.model_fields_set:
                    raise ValueError(f'"{option}" doesn\'t apply with "format: deduplicated", dumps are stored uncompressed')

        # it has a default, so only a value set in the config can be a mistake
        if 'zstd_threads' in values.model_fields_set and values.compress != 'zstd':
            raise ValueError('"zstd_threads" only applies with "compress: zstd"')

        return values

    @property
    def deduplicated(self) -> bool:
        return self.format == 'deduplicated'

class VmaHeaders(StreamTransform):
    """
    Blanks the uuid and checksum of every extent header in a vzdump archive (VMA, see vma_spec.txt of pve-qemu), so unchanged VM data deduplicates.
    Both are rebuilt on restore, byte for byte: the uuid is kept in the archive header, the checksum is computed again.
    """
    # the archive header size is known after its first 60 bytes
    _archive_start: int = 60
    _min_archive_header: int = 12288
    _extent_header: int = 512
    _block_size: int = 4096
    _blocks_per_extent: int = 59

    def __init__(self, *, reverse: bool = False) -> None:
        super().__init__(reverse=reverse)

        self._buffer: bytearray = bytearray()
        self._header_size: int | None = None
        self._uuid: bytes | None = None
        # extent data still to pass through unchanged
        self._data_left: int = 0
        self._extents: int = 0

    def feed(self, data: bytes) -> bytes:
        out = []
        view = memoryview(data)

        while view:
            if self._data_left:
                take = min(len(view), self._data_left)
                out.append(view[:take])
                self._data_left -= take
                view = view[take:]
                continue

            needed = self._needed()
            take = min(len(view), needed - len(self._buffer))
            self._buffer += view[:take]
            view = view[take:]

            if len(self._buffer) == needed:
                out.append(self._header())

        return b''.join(out)

    def finish(self) -> None:
        if self._uuid is None:
            raise StreamTransformError('Stream ended inside the VMA archive header')

        if self._buffer or self._data_left:
            raise StreamTransformError(f'Stream ended inside VMA extent {self._extents}')

    def _needed(self) -> int:
        if self._uuid is not None:
            return self._extent_header

        return self._header_size or self._archive_start

    def _header(self) -> bytes:
        if self._uuid is None:
            return self._archive_header()

        header = self._extent()
        self._buffer = bytearray()

        return header

    def _archive_header(self) -> bytes:
        header = self._buffer

        if self._header_size is None:
            if header[:4] != b'VMA\0' or struct.unpack('>I', header[4:8])[0] != 1:
                raise StreamTransformError('Not a VMA version 1 archive')

            self._header_size = struct.unpack('>I', header[56:60])[0]

            if self._header_size < self._min_archive_header or self._header_size % 512:
                raise StreamTransformError(f'Unexpected VMA archive header size {self._header_size}')

            # the rest of the header follows
            return b''

        if self._md5(header, 32) != header[32:48]:
            raise StreamTransformError('VMA archive header checksum mismatch')

        self._uuid = bytes(header[8:24])
        self._buffer = bytearray()

        return bytes(header)

    def _extent(self) -> bytes:
        header = self._buffer
        number = self._extents

        if header[:4] != b'VMAE':
            raise StreamTransformError(f'VMA extent {number}: bad magic')

        block_count = struct.unpack('>H', header[6:8])[0]
        # the top 16 bits of each block info mark the cluster's non-zero 4 KiB blocks, which are the only ones stored
        infos = struct.unpack(f'>{self._blocks_per_extent}Q', header[40:self._extent_header])

        if sum(bin(info >> 48).count('1') for info in infos) != block_count:
            raise StreamTransformError(f'VMA extent {number}: block count does not match the block masks')

        if not self._reverse:
            if header[8:24] != self._uuid:
                raise StreamTransformError(f'VMA extent {number}: uuid differs from the archive uuid')

            # restore rebuilds the header from the archive uuid, so it has to give back this exact checksum
            if self._md5(header, 24) != header[24:40]:
                raise StreamTransformError(f'VMA extent {number}: header checksum mismatch')

            header[8:40] = bytes(32)
        else:
            if header[8:40] != bytes(32):
                raise StreamTransformError(f'VMA extent {number}: uuid and checksum are set, not a transformed archive')

            header[8:24] = self._uuid
            header[24:40] = self._md5(header, 24)

        self._data_left = block_count * self._block_size
        self._extents += 1

        return bytes(header)

    def _md5(self, header: bytearray, offset: int) -> bytes:
        # a VMA checksum covers its header with the checksum field zeroed
        return hashlib.md5(header[:offset] + bytes(16) + header[offset + 16:]).digest()

class ProxmoxVmsHandler(BackupHandler):
    handler: str = 'proxmox_vms'
    transforms = {'vma': VmaHeaders}
    
    def __init__(self, model: ProxmoxVmsHandlerModel, *args, **kwargs) -> None:
        super().__init__(model, *args, **kwargs)
        
        self._limit: list[int] = model.limit
        self._exclude: list[int] = model.exclude
        self._bwlimit: int | None = model.bwlimit
        self._mode: str = model.mode
        self._compress: str = model.compress
        self._zstd_threads: int = model.zstd_threads
        self._fleecing: str | None = model.fleecing
        self._deduplicated: bool = model.deduplicated

        self._compression_types = {
            'zstd': 'vma.zst',
            'gzip': 'vma.gz',
            'lzo': 'vma.lzo',
            'none': 'vma',
        }

    @classmethod
    def item_file(cls, item: str) -> str:
        return f'vzdump-qemu-{item}'

    @classmethod
    def file_item(cls, name: str) -> str | None:
        match = re.fullmatch(r'vzdump-qemu-(\d+)\.vma(\.\w+)?', name)

        return match.group(1) if match else None

    async def backup(self) -> None:
        self._logger.info(f'Fetching VM list from "{self._host}"')
        
        try:
            exec_ret = await self._host.exec(['qm', 'list'])
        except Exception as e:
            raise BackupHandlerError(f'Failed to fetch VM list: {e}')
        
        vms = [int(line.split()[0]) for line in exec_ret.splitlines()[1:] if line.strip()]
        
        for vm in self._select(vms, self._limit, self._exclude, 'VMs'):
            await self._backup_vm(vm)
            
    async def _backup_vm(self, vm: int) -> None:
        # deduplicated dumps are uncompressed, and read by a single worker so their blocks are in the same order every time
        compress = 'none' if self._deduplicated else self._compress

        cmd_options = [
            ('mode', self._mode),
            ('compress', '0' if compress == 'none' else compress),
            ('notification-mode', 'legacy-sendmail'),
            'stdout',
        ]
        
        if self._bwlimit:
            cmd_options.append(('bwlimit', str(self._bwlimit)))

        # writes of the VM during the backup wait for a local image instead of the transfer, and don't change the block order of a deduplicated dump
        if self._fleecing:
            cmd_options.append(('fleecing', f'enabled=1,storage={self._fleecing}'))
        
        if self._deduplicated:
            cmd_options.append(('performance', 'max-workers=1'))

        # vzdump compresses with a single thread unless told otherwise, 0 uses half of the host cores
        if compress == 'zstd':
            cmd_options.append(('zstd', str(self._zstd_threads)))
        
        cmd_options = CmdExec.parse_cmd_options(cmd_options)
        file_name = f'{self.item_file(str(vm))}.{self._compression_types[compress]}'

        self._logger.info(f'Streaming vzdump for VM {vm} from "{self._host}"')

        try:
            # the per-backup fields of the archive's headers are blanked where the dump is deduplicated
            await self._writer.stream(['vzdump', str(vm), *cmd_options], file_name, transform='vma')
        except CmdExecProcessError as e:
            # vzdump logs its progress too, its last ERROR: line says why it failed
            errors = [line.removeprefix('ERROR: ') for line in str(e).splitlines() if line.startswith('ERROR: ')]

            if not errors:
                raise

            raise BackupHandlerError(errors[-1]) from e