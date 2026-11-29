import os
import ssl
import posixpath
import asyncio
import datetime
import aioftp
from typing import Literal
from pydantic import field_validator, model_validator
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
    verify_tls: bool = True

    @field_validator('limit', mode='after')
    @classmethod
    def validate_limit(cls, limit):
        relative = [path for path in limit if not os.path.isabs(path)]

        if relative:
            raise ValueError(f'Invalid limit paths {", ".join(relative)}. Paths must be absolute')

        return limit

    @field_validator('server', mode='after')
    @classmethod
    def validate_server(cls, server):
        host, separator, port = server.rpartition(':')

        if separator and (not host or not port.isdigit() or not 1 <= int(port) <= 65535):
            raise ValueError(f'Invalid server "{server}". Expected <host> or <host>:<port>')

        return server

    @model_validator(mode='after')
    @classmethod
    def validate_after(cls, values):
        # it has a default, so only a value set in the config can be a mistake
        if 'tls_mode' in values.model_fields_set and not values.tls:
            raise ValueError('"tls_mode" only applies with "tls: true"')

        return values


# ftps the way vsftpd and pure-ftpd expect it, in both tls modes: the server starts tls on a data connection only after the transfer command, so the handshake goes after it
class FtpsClient(aioftp.Client):
    def __init__(self, *args, explicit_tls_context: ssl.SSLContext | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)

        self._explicit_tls_context: ssl.SSLContext | None = explicit_tls_context

    async def upgrade_to_tls(self, sslcontext: ssl.SSLContext | None = None) -> None:
        await super().upgrade_to_tls(sslcontext or self._explicit_tls_context)

    async def login(self, *args, **kwargs) -> None:
        await super().login(*args, **kwargs)

        # explicit mode protects data connections when upgrading, implicit mode has to ask for it
        if self.ssl:
            await self._send_tls_protection_commands()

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
        host, separator, port = model.server.rpartition(':')
        self._server: str = host if separator else model.server
        self._port: int | None = int(port) if separator else None
        self._user: str | None = model.user
        self._password: str | None = model.password
        self._verify_tls: bool = model.verify_tls

    async def backup(self, dest: PathModel, dest_link: PathModel | None = None) -> None:
        host = self._server
        # implicit tls starts encrypted on 990, explicit upgrades with AUTH TLS on 21
        explicit = self._tls and self._tls_mode == 'explicit'
        port = self._port or (990 if self._tls and not explicit else 21)
        user = self._user or 'anonymous'
        password = self._password or ''
        ssl_context = None

        if self._tls:
            ssl_context = ssl.create_default_context()

            # for self-signed certificates, which are common on NAS and routers
            if not self._verify_tls:
                ssl_context.check_hostname = False
                ssl_context.verify_mode = ssl.CERT_NONE

        self._logger.info(f'Connecting to FTP{f"S ({self._tls_mode})" if self._tls else ""} server "{host}:{port}"')

        if self._mode == 'incremental':
            self._logger.info('Using incremental backup mode')
        else:
            self._logger.info('Using full backup mode')

        # an unresponsive server fails the backup like an unreachable ssh host, instead of hanging it
        options = {'connection_timeout': 30, 'socket_timeout': 60}

        if self._tls:
            options = {**options, 'ssl': None if explicit else ssl_context, 'explicit_tls_context': ssl_context}

        client = FtpsClient if self._tls else aioftp.Client

        try:
            async with client.context(host, port=port, user=user, password=password, upgrade_to_tls=explicit, **options) as list_client:
                async with client.context(host, port=port, user=user, password=password, upgrade_to_tls=explicit, **options) as download_client:
                    for src_path in self._src_paths:
                        self._logger.info(f'Downloading "{src_path}" from "{host}"')
                        await self._download_path(list_client, download_client, src_path, dest, dest_link)
        except asyncio.TimeoutError:
            # aioftp's timeouts carry no message
            raise BackupHandlerError(f'FTP server "{host}:{port}" did not respond in time', 1044)

    async def _download_path(self, list_client: aioftp.Client, download_client: aioftp.Client, src_path: str, dest: PathModel, dest_link: PathModel | None = None) -> None:
        try:
            async for remote_path, info in list_client.list(src_path, recursive=True):
                remote_path_str = str(remote_path)

                if self._is_excluded(remote_path_str):
                    self._logger.debug(f'Skipping excluded path "{remote_path_str}"')
                    continue

                if info['type'] == 'file':
                    relative_path = posixpath.normpath(remote_path_str.lstrip('/'))

                    # names come from the server, a malicious one could otherwise write anywhere on the backup server
                    if posixpath.isabs(relative_path) or relative_path == '.' or relative_path.split('/')[0] == '..':
                        raise BackupHandlerError(f'FTP server listed an unsafe path "{remote_path_str}", refusing to back it up', 1043)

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
