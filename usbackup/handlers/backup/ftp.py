import os
import ssl
import asyncio
import datetime
import aioftp
from typing import Literal
from aioftp.client import ListInfo, DataConnectionThrottleStreamIO
from aioftp.common import SSLSessionBoundContext, async_enterable
from usbackup.models.path import PathModel
from usbackup.handlers.backup import HandlerBaseModel, BackupHandler, BackupHandlerError


class FtpHandlerModel(HandlerBaseModel):
    handler: str = 'ftp'
    limit: list[str] = []
    exclude: list[str] = []
    tls: bool = False
    tls_mode: Literal['implicit', 'explicit'] = 'implicit'
    mode: Literal['incremental', 'full'] = 'incremental'
    server: str
    user: str | None = None
    password: str | None = None


# explicit ftps the way pure-ftpd expects it: the server starts tls on a data connection only after the transfer command, so the handshake goes after it
class ExplicitTlsClient(aioftp.Client):
    async def _open_connection(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self._stream is None:
            return await super()._open_connection(host, port)

        return await asyncio.wait_for(asyncio.open_connection(host, port), self.connection_timeout)

    @async_enterable
    async def get_stream(self, command: str | None = None, expected_codes=(), wait_codes=(), censor_after: int | None = None, conn_type='I', offset: int = 0) -> DataConnectionThrottleStreamIO:
        reader, writer = await self.get_passive_connection(conn_type)

        if offset:
            await self.command('REST ' + str(offset), '350')

        await self.command(command, expected_codes, wait_codes, censor_after)

        # same context and session as the control connection, verified against the server name rather than the passive ip
        control = self.stream.writer.transport.get_extra_info('ssl_object')
        context = SSLSessionBoundContext(ssl.PROTOCOL_TLS_CLIENT, context=control.context, session=control.session)
        await writer.start_tls(context, server_hostname=self.server_host)

        return DataConnectionThrottleStreamIO(self, reader, writer, throttles={'_': self.throttle}, timeout=self.socket_timeout)


class FtpHandler(BackupHandler):
    handler: str = 'ftp'

    def __init__(self, model: FtpHandlerModel, *args, **kwargs) -> None:
        super().__init__(model, *args, **kwargs)

        self._src_paths: list[str] = self._gen_src_paths(model.limit)
        self._exclude: list[str] = model.exclude
        self._tls: bool = model.tls
        self._tls_mode: str = model.tls_mode
        self._mode: str = model.mode
        self._server: str = model.server
        self._user: str | None = model.user
        self._password: str | None = model.password

    async def backup(self, dest: PathModel, dest_link: PathModel | None = None) -> None:
        host = self._server
        # implicit tls starts encrypted on 990, explicit upgrades with AUTH TLS on 21
        explicit = self._tls and self._tls_mode == 'explicit'
        port = 990 if self._tls and not explicit else 21
        user = self._user or 'anonymous'
        password = self._password or ''

        ssl_context = ssl.create_default_context() if self._tls and not explicit else None

        self._logger.info(f'Connecting to FTP{f"S ({self._tls_mode})" if self._tls else ""} server "{host}:{port}"')

        if self._mode == 'incremental':
            self._logger.info('Using incremental backup mode')
        else:
            self._logger.info('Using full backup mode')

        client = ExplicitTlsClient if explicit else aioftp.Client

        async with client.context(host, port=port, user=user, password=password, upgrade_to_tls=explicit, ssl=ssl_context) as list_client:
            async with client.context(host, port=port, user=user, password=password, upgrade_to_tls=explicit, ssl=ssl_context) as download_client:
                for src_path in self._src_paths:
                    self._logger.info(f'Downloading "{src_path}" from "{host}"')
                    await self._download_path(list_client, download_client, src_path, dest, dest_link)

    async def _download_path(self, list_client: aioftp.Client, download_client: aioftp.Client, src_path: str, dest: PathModel, dest_link: PathModel | None = None) -> None:
        try:
            async for remote_path, info in list_client.list(src_path, recursive=True):
                remote_path_str = str(remote_path)

                if self._is_excluded(remote_path_str):
                    self._logger.debug(f'Skipping excluded path "{remote_path_str}"')
                    continue

                if info['type'] == 'file':
                    relative_path = remote_path_str.lstrip('/')
                    local_path = dest.join(relative_path)
                    local_dir = os.path.dirname(local_path.path)

                    os.makedirs(local_dir, exist_ok=True)

                    if self._mode == 'incremental' and dest_link is not None:
                        link_path = dest_link.join(relative_path)

                        if self._can_hardlink(link_path.path, info):
                            self._logger.debug(f'Hard-linking "{remote_path_str}" from previous backup')
                            os.link(link_path.path, local_path.path)
                            continue

                    self._logger.debug(f'Downloading "{remote_path_str}"')

                    await download_client.download(remote_path_str, local_path.path, write_into=True)
                    self._stamp_mtime(local_path.path, info)
        except aioftp.StatusCodeError as e:
            raise BackupHandlerError(f'Failed to download FTP path "{src_path}": {e}', 1040)

    def _can_hardlink(self, local_path: str, info: ListInfo) -> bool:
        if not os.path.isfile(local_path):
            return False

        remote_size = int(info.get('size', -1))
        remote_mtime = self._parse_mtime(info.get('modify', ''))

        if remote_size < 0 or remote_mtime is None:
            return False

        stat = os.stat(local_path)

        size_match = stat.st_size == remote_size
        mtime_match = abs(stat.st_mtime - remote_mtime.timestamp()) <= 1

        return size_match and mtime_match

    def _stamp_mtime(self, local_path: str, info: ListInfo) -> None:
        remote_mtime = self._parse_mtime(info.get('modify', ''))

        if remote_mtime is not None:
            mtime_ts = remote_mtime.timestamp()
            os.utime(local_path, (mtime_ts, mtime_ts))

    def _parse_mtime(self, modify: str) -> datetime.datetime | None:
        for fmt in ('%Y%m%d%H%M%S', '%Y%m%d%H%M%S.%f'):
            try:
                return datetime.datetime.strptime(modify, fmt).replace(tzinfo=datetime.timezone.utc)
            except (ValueError, TypeError):
                continue
        return None

    def _gen_src_paths(self, limit: list[str]) -> list[str]:
        src_paths = []

        if limit:
            for src in limit:
                # make sure all sources are absolute paths
                if not os.path.isabs(src):
                    raise BackupHandlerError(f'Invalid limit "{src}". Path must be absolute', 1042)

                # make sure paths end with a slash
                if not src.endswith('/'):
                    src += '/'

                src_paths.append(src)
        else:
            src_paths = ['/']

        return src_paths

    def _is_excluded(self, path: str) -> bool:
        for exclude in self._exclude:
            if path == exclude or path.startswith(exclude.rstrip('/') + '/'):
                return True
        return False
