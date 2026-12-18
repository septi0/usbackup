import logging
import asyncio
import hashlib
import shlex
import os
import sys
from usbackup.models.host import HostModel
from usbackup.libraries.stream_transform import StreamTransform
from typing import IO, Any

__all__ = ['CmdExec', 'CmdExecError', 'CmdExecProcessError']

class CmdExecError(Exception):
    pass

class CmdExecProcessError(Exception):
    def __init__(self, message: str, code: int | None = 0, output: str = ''):
        super().__init__(message)
        self.code = code
        self.output = output

class CmdExec:
    # private directory holding the control sockets of reusable ssh connections, None disables reuse
    _ssh_control_dir: str | None = None
    # one reusable connection per remote host, closed on exit
    _ssh_connections: dict[str, HostModel] = {}
    # idle reusable connections close themselves after this many seconds
    _ssh_control_persist: int = 60
    # longer error output keeps this many lines from its start and as many from its end
    _error_lines_kept: int = 10
    # streams read through Python are read in parts of this size
    _read_size: int = 1024 * 1024
    # unreachable hosts fail after 30 s and dead connections are detected within about a minute, instead of hanging
    ssh_timeout_opts: list[str] = ['-o', 'ConnectTimeout=30', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=4']
    
    @classmethod
    async def exec(
        cls, cmd: list,
        *,
        host: HostModel | None = None,
        reuse_ssh: bool = False,
        input: str | None = None,
        env=None,
        strip: bool = True,
        ok_codes: tuple[int, ...] = (),
        stdin: int | IO[Any] | None = asyncio.subprocess.PIPE,
        stdout: int | IO[Any] | None = asyncio.subprocess.PIPE,
        stderr: int | IO[Any] | None = asyncio.subprocess.PIPE
    ) -> str:
        if host and not host.local:
            cmd = cls.gen_ssh_cmd(cmd, host, reuse=reuse_ssh)
            env = cls.gen_ssh_env(host, env)
        
        logging.debug(f'Executing command: {[*cmd]}')
        
        if not env:
            env = None

        process = await asyncio.create_subprocess_exec(*cmd, stdin=stdin, stdout=stdout, stderr=stderr, env=env)

        if input and process.stdin is not None:
            # file names that aren't valid UTF-8 go back as the bytes they were read as
            process.stdin.write(input.encode('utf-8', errors='surrogateescape'))
            process.stdin.close()

        try:
            out, err = await process.communicate()
        except asyncio.CancelledError:
            await cls._terminate(process)
            raise
        
        # file names that aren't valid UTF-8 keep their bytes, and passed back to a command they are the same name
        result = out.decode('utf-8', errors='surrogateescape') if out else ''

        if process.returncode != 0 and process.returncode not in ok_codes:
            raise CmdExecProcessError(cls._gen_error_message(cmd, err, process.returncode), process.returncode, result)

        # without strip, an output whose last line ends with a space (e.g. a file name) is kept as it is
        return result.strip() if strip else result
    
    @classmethod
    async def pipe(cls, src_cmd: list, dst_cmd: list, *, src_host: HostModel | None = None, dst_host: HostModel | None = None, reuse_ssh: bool = False, src_ok_codes: tuple[int, ...] = ()) -> str:
        """
        Pipe the stdout of src_cmd into stdin of dst_cmd.
        Each end can optionally run on a remote host via SSH, connection reuse only applies to dst_host.
        Exit codes of src_cmd in src_ok_codes count as success, its error output is then returned as a warning.
        """
        src_env = None
        dst_env = None
        
        if src_host and not src_host.local:
            src_cmd = cls.gen_ssh_cmd(src_cmd, src_host)
            src_env = cls.gen_ssh_env(src_host)
        
        if dst_host and not dst_host.local:
            dst_cmd = cls.gen_ssh_cmd(dst_cmd, dst_host, reuse=reuse_ssh)
            dst_env = cls.gen_ssh_env(dst_host)

        stages = [(src_cmd, src_env), (dst_cmd, dst_env)]
        
        logging.debug(f'Piping: {" | ".join(str(cmd) for cmd, _ in stages)}')

        processes = []
        stdin = None

        try:
            for index, (cmd, env) in enumerate(stages):
                r_fd, w_fd = os.pipe() if index < len(stages) - 1 else (None, None)
                
                try:
                    processes.append(await asyncio.create_subprocess_exec(*cmd, stdin=stdin, stdout=w_fd, stderr=asyncio.subprocess.PIPE, env=env))
                finally:
                    # the child has its own copies, the parent keeps only the read end for the next command
                    for fd in (stdin, w_fd):
                        if fd is not None:
                            os.close(fd)
                    
                    stdin = r_fd
        except BaseException:
            if stdin is not None:
                os.close(stdin)
            
            await asyncio.gather(*(cls._terminate(process) for process in processes))
            raise

        try:
            results = await asyncio.gather(*(process.communicate() for process in processes))
        except asyncio.CancelledError:
            await asyncio.gather(*(cls._terminate(process) for process in processes))
            raise

        src_code, src_err = processes[0].returncode, results[0][1]
        failed = [(cmd, process.returncode, err) for index, ((cmd, _), process, (_, err)) in enumerate(zip(stages, processes, results)) if process.returncode != 0 and not (index == 0 and process.returncode in src_ok_codes)]

        # a failing command breaks the pipe of the ones before it (locally a signal, over ssh an exit code), never the ones after it
        if failed:
            cmd, code, err = failed[-1]
            raise CmdExecProcessError(cls._gen_error_message(cmd, err, code), code)
        
        return cls._gen_error_message(src_cmd, src_err, src_code) if src_code != 0 else ''
    
    @classmethod
    async def pipe_through(cls, src_cmd: list, dst_cmd: list, transform: StreamTransform | None, *, src_host: HostModel | None = None, dst_env: dict | None = None, src_ok_codes: tuple[int, ...] = ()) -> tuple[str, str]:
        """
        Pipe the stdout of src_cmd, run on src_host, through transform into the stdin of the local dst_cmd. Returns the output of dst_cmd,
        and the error output of src_cmd when it exited with one of src_ok_codes, as a warning.
        The stdin of dst_cmd is closed only after src_cmd succeeded and transform accepted the whole stream, otherwise dst_cmd is stopped,
        so a command that saves its input on end of file (e.g. a backup from stdin) never saves a cut off stream.
        """
        dst = await asyncio.create_subprocess_exec(*dst_cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=dst_env)
        dst_output = asyncio.ensure_future(asyncio.gather(dst.stdout.read(), dst.stderr.read()))

        async def write(data: bytes) -> None:
            dst.stdin.write(data)
            await dst.stdin.drain()

        try:
            warning = await cls._read_through(src_cmd, src_host, transform, write, ok_codes=src_ok_codes)
        except BaseException as e:
            await cls._terminate(dst)
            await dst_output

            # dst stopping first breaks the pipe, its own error says why
            if isinstance(e, (BrokenPipeError, ConnectionResetError)) and dst.returncode:
                raise CmdExecProcessError(cls._gen_error_message(dst_cmd, (await dst_output)[1], dst.returncode), dst.returncode) from e

            raise

        dst.stdin.close()

        try:
            out, err = await dst_output
            await dst.wait()
        except asyncio.CancelledError:
            await cls._terminate(dst)
            raise

        if dst.returncode != 0:
            raise CmdExecProcessError(cls._gen_error_message(dst_cmd, err, dst.returncode), dst.returncode)

        return out.decode('utf-8').strip(), warning

    @classmethod
    async def stream_to_file(cls, cmd: list, path: str, transform: StreamTransform | None, *, env: dict | None = None, host: HostModel | None = None) -> None:
        """
        Write the stdout of cmd, run on host, through transform into the new local file at path, or to stdout when path is -, failing if either fails.
        """
        if path == '-':
            return await cls._stream_to_stdout(cmd, host, transform, env=env)

        with open(path, 'xb') as file:
            async def write(data: bytes) -> None:
                file.write(data)

            await cls._read_through(cmd, host, transform, write, env=env)

    @classmethod
    async def _stream_to_stdout(cls, cmd: list, host: HostModel | None, transform: StreamTransform | None, *, env: dict | None = None) -> None:
        out = sys.stdout.buffer

        async def write(data: bytes) -> None:
            out.write(data)

        try:
            await cls._read_through(cmd, host, transform, write, env=env)
            out.flush()
        except BrokenPipeError:
            # whatever reads the output stopped, Python would otherwise fail again flushing stdout at exit
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            raise CmdExecError('The output was closed before the whole file was sent')

    @classmethod
    async def _read_through(cls, cmd: list, host: HostModel | None, transform: StreamTransform | None, write, *, env: dict | None = None, ok_codes: tuple[int, ...] = ()) -> str:
        if host and not host.local:
            cmd = cls.gen_ssh_cmd(cmd, host)
            env = cls.gen_ssh_env(host, env)

        logging.debug(f'Reading through {type(transform).__name__ if transform else "nothing"}: {cmd}')

        process = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
        # read alongside, a command writing much to stderr (e.g. progress) would otherwise block
        err = asyncio.ensure_future(process.stderr.read())

        try:
            while data := await process.stdout.read(cls._read_size):
                await write(transform.feed(data) if transform else data)

            await process.wait()

            if process.returncode != 0 and process.returncode not in ok_codes:
                raise CmdExecProcessError(cls._gen_error_message(cmd, await err, process.returncode), process.returncode)

            if transform:
                transform.finish()
        except BaseException:
            # asyncio only sees the process end once its output is read to the end, so the rest is read and dropped
            async def drop_rest() -> None:
                while await process.stdout.read(cls._read_size):
                    pass

            rest = asyncio.ensure_future(drop_rest())
            await cls._terminate(process)
            await rest
            raise
        finally:
            await err

        return cls._gen_error_message(cmd, await err, process.returncode) if process.returncode != 0 else ''

    @classmethod
    def _gen_error_message(cls, cmd: list, stderr: bytes | None, code: int | None) -> str:
        # stderr is None when the caller did not capture it
        message = (stderr or b'').decode('utf-8').strip()
        
        # commands failing without any output still get a meaningful message
        if not message:
            message = f'Command "{cmd[0]}" exited with code {code}'
        
        lines = message.splitlines()
        
        # the first lines say what started, the last ones why it stopped, thousands of them (e.g. rsync file errors) would bloat stats, logs and reports
        kept = cls._error_lines_kept

        if len(lines) > 2 * kept:
            message = '\n'.join([*lines[:kept], f'... ({len(lines) - 2 * kept} more lines)', *lines[-kept:]])
        
        return message
    
    @classmethod
    async def _terminate(cls, process: asyncio.subprocess.Process, timeout: float = 10) -> None:
        """
        Terminate a running process, killing it if it does not exit within the timeout.
        """
        if process.returncode is not None:
            return
        
        try:
            process.terminate()
        except ProcessLookupError:
            return
        
        try:
            await asyncio.wait_for(process.wait(), timeout)
        except asyncio.TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            
            await process.wait()

    @classmethod
    def parse_cmd_options(cls, options: list, *, arg_separator: str = ''):
        cmd_options = []
        
        for option in options:
            if isinstance(option, tuple):
                if arg_separator:
                    cmd_options.append(f'--{option[0]}{arg_separator}{option[1]}')
                else:
                    cmd_options.append(f'--{option[0]}')
                    cmd_options.append(option[1])
            else:
                cmd_options.append(f'--{option}')

        return cmd_options
    
    @classmethod
    def gen_ssh_cmd(cls, cmd: list, host: HostModel, *, reuse: bool = False) -> list:
        if not cmd or not host:
            raise CmdExecError("Command or host not specified")

        cmd_prefix, ssh_opts = cls.gen_ssh_opts(host, reuse=reuse)
        
        return [*cmd_prefix, 'ssh', *ssh_opts, cls.gen_ssh_remote(host), 'exec', shlex.join(cmd)]
    
    @classmethod
    def gen_ssh_opts(cls, host: HostModel, *, reuse: bool = False) -> tuple[list, list]:
        """
        Generate the command prefix and the ssh options needed to connect to host.
        """
        cmd_prefix = []
        ssh_opts = [*cls.ssh_timeout_opts]

        # the password is passed through the environment (see gen_ssh_env), never on the command line where ps and logs can see it
        if host.password:
            cmd_prefix += ['sshpass', '-e']
        else:
            ssh_opts += ['-o', 'PasswordAuthentication=No', '-o', 'BatchMode=yes']

        if host.port:
            ssh_opts += ['-p', str(host.port)]
 
        control_path = cls._get_ssh_control_path(host) if reuse else None
        
        if control_path:
            ssh_opts += ['-o', 'ControlMaster=auto', '-o', f'ControlPath={control_path}', '-o', f'ControlPersist={cls._ssh_control_persist}']
        
        return cmd_prefix, ssh_opts
    
    @classmethod
    def gen_ssh_env(cls, host: HostModel, env: dict | None = None) -> dict | None:
        """
        Generate the environment needed to connect to host, extending env (or the current environment).
        """
        if not host.password:
            return env
        
        return {**(env or os.environ), 'SSHPASS': str(host.password)}
    
    @classmethod
    def enable_ssh_reuse(cls, control_dir: str) -> bool:
        """
        Enable reusable ssh connections with control sockets in control_dir. Returns False if the directory is not safe to use.
        """
        try:
            os.makedirs(control_dir, mode=0o700, exist_ok=True)
            stat = os.stat(control_dir)
            
            if stat.st_uid != os.getuid():
                return False
            
            # a control socket grants access to its authenticated connection, so only the owner may reach it
            if stat.st_mode & 0o077:
                os.chmod(control_dir, 0o700)
        except OSError:
            return False
        
        # unix socket paths are limited to 108 bytes, control socket names are 40 characters long
        if len(control_dir) + 41 >= 108:
            return False
        
        cls._ssh_control_dir = control_dir
        
        return True
    
    @classmethod
    async def close_ssh_connections(cls) -> None:
        """
        Close the reusable ssh connections opened by this process.
        """
        for control_path, host in list(cls._ssh_connections.items()):
            del cls._ssh_connections[control_path]
            
            if not os.path.exists(control_path):
                continue
            
            try:
                await cls.exec(['ssh', '-o', f'ControlPath={control_path}', '-O', 'exit', cls.gen_ssh_remote(host)])
            except CmdExecProcessError as e:
                logging.debug(f'Failed to close ssh connection {control_path}: {e}')
    
    @classmethod
    def _get_ssh_control_path(cls, host: HostModel) -> str | None:
        if cls._ssh_control_dir is None:
            return None
        
        # connections are per process, so a process closing its connections on exit never cuts off another one
        connection = f'{os.getpid()}/{host.user}@{host.host}:{host.port}'
        control_path = os.path.join(cls._ssh_control_dir, hashlib.sha1(connection.encode('utf-8')).hexdigest())
        
        cls._ssh_connections[control_path] = host
        
        return control_path
    
    @classmethod
    def gen_ssh_remote(cls, host: HostModel) -> str:
        if host.user is not None:
            return f"{host.user}@{host.host}"
            
        return host.host