from typing import Literal
from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from usbackup.libraries.cmd_exec import CmdExecProcessError
from usbackup.handlers.backup import HandlerBaseModel, BackupHandler, BackupHandlerError

class CommandModel(BaseModel):
    cmd: str
    file: str
    compress: Literal['zstd', 'gzip', 'none'] = 'none'
    
    model_config = ConfigDict(extra='forbid')
    
    @field_validator('cmd', mode='after')
    @classmethod
    def validate_cmd(cls, cmd):
        if not cmd.strip():
            raise ValueError('Command must not be empty')
        
        return cmd
    
    @field_validator('file', mode='after')
    @classmethod
    def validate_file(cls, file):
        # the output always lands in the command folder of the version, never anywhere else
        if not file or '/' in file or file in ('.', '..'):
            raise ValueError(f'Invalid file "{file}". It must be a plain file name')
        
        return file
    
    @property
    def output_file(self) -> str:
        return self.file + {'zstd': '.zst', 'gzip': '.gz', 'none': ''}[self.compress]

class CommandHandlerModel(HandlerBaseModel):
    handler: str = 'command'
    commands: list[CommandModel]
    
    @model_validator(mode='before')
    @classmethod
    def validate_before(cls, values):
        # the options of a single command moved into the list in 4.2.0
        moved = [option for option in ('cmd', 'file', 'compress') if isinstance(values, dict) and option in values]
        
        if moved:
            raise ValueError(f'Move {", ".join(moved)} into "commands", e.g. commands: [{{cmd: ..., file: ...}}]')
        
        return values
    
    @field_validator('commands', mode='after')
    @classmethod
    def validate_commands(cls, commands):
        if not commands:
            raise ValueError('commands must list at least one command')
        
        # the commands write into the same folder, so their files must not overwrite each other
        files = [command.output_file for command in commands]
        duplicates = sorted({file for file in files if files.count(file) > 1})
        
        if duplicates:
            raise ValueError(f'Commands write the same file: {", ".join(duplicates)}')
        
        return commands
    
    def required_tools(self) -> dict[str, str]:
        # the output is compressed on the backup server
        return {command.compress: f'command handler "{command.file}": compress' for command in self.commands if command.compress != 'none'}

class CommandHandler(BackupHandler):
    handler: str = 'command'
    
    def __init__(self, model: CommandHandlerModel, *args, **kwargs) -> None:
        super().__init__(model, *args, **kwargs)
        
        self._commands: list[CommandModel] = model.commands
    
    async def backup(self) -> None:
        for command in self._commands:
            await self._backup_command(command)
    
    async def _backup_command(self, command: CommandModel) -> None:
        file = command.output_file
        
        self._logger.info(f'Streaming the output of "{command.cmd}" from "{self._host}" to "{file}"')
        
        # compressed on the backup server, so a failing command is never hidden behind a successful compressor
        try:
            await self._writer.stream(['sh', '-c', command.cmd], file, compress=None if command.compress == 'none' else command.compress)
        except CmdExecProcessError as e:
            raise BackupHandlerError(f'Command "{command.cmd}" failed: {e}')
