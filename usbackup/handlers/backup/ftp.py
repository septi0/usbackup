import os
import ssl
import asyncio
import datetime
import contextlib
import aioftp
from typing import Literal, AsyncIterator
from pydantic import field_validator, model_validator
from aioftp.client import DataConnectionThrottleStreamIO
from aioftp.common import SSLSessionBoundContext, async_enterable
from usbackup.handlers.backup import HandlerBaseModel, BackupHandler, BackupHandlerError


class FtpHandlerModel(HandlerBaseModel):
    handler: str = 'ftp'
    limit: list[str] = []
    exclude: list[str] = []
    tls: bool = False
    tls_mode: Literal['implicit', 'explicit'] = 'implicit'
    format: Literal['incremental', 'full'] = 'incremental'
    server: str
    user: str | None = None
    password: str | None = None
    verify_tls: bool = True
    renamed = {'mode': 'format'}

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
        self._format: str = model.format
        host, separator, port = model.server.rpartition(':')
        self._server: str = host if separator else model.server
        self._port: int | None = int(port) if separator else None
        self._user: str | None = model.user
        self._password: str | None = model.password
        self._verify_tls: bool = model.verify_tls

    async def backup(self) -> None:
        host = self._server
        # implicit tls starts encrypted on 990, explicit upgrades with AUTH TLS on 21
        explicit = self._tls and self._tls_mode == 'explicit'
        port = self._port or (990 if self._tls and not explicit else 21)

        self._logger.info(f'Connecting to FTP{f"S ({self._tls_mode})" if self._tls else ""} server "{host}:{port}"')
        self._logger.info(f'Using {self._format} backup format')

        client = FtpsClient if self._tls else aioftp.Client
        options = {'port': port, 'user': self._user or 'anonymous', 'password': self._password or '', 'upgrade_to_tls': explicit, **self._client_options(explicit)}

        try:
            async with contextlib.AsyncExitStack() as stack:
                # one connection lists while the other downloads
                list_client = await self._connect(stack, client, host, port, options)
                download_client = await self._connect(stack, client, host, port, options)

                for src_path in self._src_paths:
                    self._logger.info(f'Downloading "{src_path}" from "{host}"')
                    await self._download_path(list_client, download_client, src_path)
        except asyncio.TimeoutError:
            # aioftp's timeouts carry no message
            raise BackupHandlerError(f'FTP server "{host}:{port}" did not respond in time')

    async def _connect(self, stack: contextlib.AsyncExitStack, client: type[aioftp.Client], host: str, port: int, options: dict) -> aioftp.Client:
        # a server that can't be reached or refuses the login is logged in one line, like an unreachable host
        try:
            return await stack.enter_async_context(client.context(host, **options))
        except asyncio.TimeoutError:
            raise
        except aioftp.StatusCodeError as e:
            response = ' '.join(line.strip() for line in (e.info if isinstance(e.info, list) else [e.info]))
            raise BackupHandlerError(f'FTP login to "{host}:{port}" failed: {e.received_codes[-1]} {response}')
        except OSError as e:
            raise BackupHandlerError(f'Failed to connect to FTP server "{host}:{port}": {e.strerror or e}')

    def _client_options(self, explicit: bool) -> dict:
        # an unresponsive server fails the backup like an unreachable ssh host, instead of hanging it
        options = {'connection_timeout': 30, 'socket_timeout': 60}

        if not self._tls:
            return options

        ssl_context = ssl.create_default_context()

        # for self-signed certificates, which are common on NAS and routers
        if not self._verify_tls:
            ssl_context.check_hostname = False
            ssl_context.verify_mode = ssl.CERT_NONE

        return {**options, 'ssl': None if explicit else ssl_context, 'explicit_tls_context': ssl_context}

    async def _download_path(self, list_client: aioftp.Client, download_client: aioftp.Client, src_path: str) -> None:
        incremental = self._format == 'incremental'
        listed = False

        try:
            async for remote_path, info in list_client.list(src_path, recursive=True):
                listed = True
                remote_path_str = str(remote_path)

                if self._is_excluded(remote_path_str):
                    self._logger.debug(f'Skipping excluded path "{remote_path_str}"')
                    continue

                if info['type'] != 'file':
                    continue

                # names come from the server, the writer refuses any that would leave the version
                name = remote_path_str.lstrip('/')
                size = int(info.get('size', -1))
                remote_mtime = self._parse_mtime(info.get('modify', ''))
                mtime = remote_mtime.timestamp() if remote_mtime else None

                if incremental and size >= 0 and mtime is not None and await self._writer.unchanged(name, size, mtime):
                    self._logger.debug(f'Hard-linking "{remote_path_str}" from previous backup')
                    continue

                self._logger.debug(f'Downloading "{remote_path_str}"')

                await self._writer.write(name, self._download(download_client, remote_path_str), mtime=mtime, incremental=incremental)
        except aioftp.StatusCodeError as e:
            if not listed and await self._missing(list_client, src_path):
                return

            raise BackupHandlerError(f'Failed to download FTP path "{src_path}": {e}')

        # a missing folder lists as empty on some servers and is refused by others
        if not listed:
            await self._missing(list_client, src_path)

    async def _missing(self, client: aioftp.Client, src_path: str) -> bool:
        # asked only when nothing was listed: the check lists the parent folder, which a server can refuse even for a folder it lists (the root always exists)
        try:
            if src_path == '/' or await client.exists(src_path):
                return False
        except aioftp.StatusCodeError:
            return False

        self._logger.warning(f'limit names paths not found on "{self._server}": {src_path.rstrip("/")}')

        return True

    async def _download(self, client: aioftp.Client, path: str) -> AsyncIterator[bytes]:
        async with client.download_stream(path) as stream:
            async for block in stream.iter_by_block():
                yield block

    def _parse_mtime(self, modify: str) -> datetime.datetime | None:
        for fmt in ('%Y%m%d%H%M%S', '%Y%m%d%H%M%S.%f'):
            try:
                return datetime.datetime.strptime(modify, fmt).replace(tzinfo=datetime.timezone.utc)
            except (ValueError, TypeError):
                continue
        return None

    def _gen_src_paths(self, limit: list[str]) -> list[str]:
        # everything when not limited, folders with a trailing slash
        return [src.rstrip('/') + '/' for src in limit] or ['/']

    def _is_excluded(self, path: str) -> bool:
        for exclude in self._exclude:
            if path == exclude or path.startswith(exclude.rstrip('/') + '/'):
                return True
        return False
