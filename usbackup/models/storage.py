from typing import Literal
from pydantic import BaseModel, ConfigDict, model_validator
from usbackup.libraries.snapshot_backends import backends
from usbackup.models.path import PathModel

class StorageModel(BaseModel):
    name: str
    path: PathModel
    # plain: a folder of files per version, deduplicated: snapshots in a repository per source
    format: Literal['plain', 'deduplicated'] = 'plain'
    auth_secret: str | None = None
    encryption_password: str | None = None

    model_config = ConfigDict(extra='forbid')

    def required_tools(self) -> dict[str, str]:
        """
        Tools run on the backup server because of this storage, with the reason for each.
        """
        tools = {'sshpass': f'storage "{self.name}": auth_secret'} if self.path.host.password and self.path.protocol == 'ssh' else {}

        if self.path.protocol == 'sftp':
            tools['sftp'] = f'storage "{self.name}": sftp storage'

        for backend in backends.get(self.format, []):
            tools.update({tool: f'storage "{self.name}": {self.format} storage' for tool in backend.required_tools()})

        return tools

    @model_validator(mode='after')
    @classmethod
    def validate_after(cls, values):
        if values.auth_secret:
            if values.path.is_local:
                raise ValueError(f'Storage "{values.name}": "auth_secret" only applies to remote storages')

            # sftp checks folders in batch mode, which never asks for a password
            if values.path.protocol == 'sftp':
                raise ValueError(f'Storage "{values.name}": sftp:// storages need an SSH key, "auth_secret" can\'t be used there')

            values.path.host.password = values.auth_secret

        # s3 keys work as a pair, a key id without its secret (or the other way around) can never log in
        if values.path.protocol == 's3' and bool(values.path.host.user) != bool(values.auth_secret):
            raise ValueError(f'Storage "{values.name}": the access key id (user in the path) and "auth_secret" must be set together')

        # plain versions are folders of files, which need a filesystem with a shell (rsync, hard links, symlinks)
        if values.format == 'plain' and values.path.protocol in ('sftp', 's3'):
            raise ValueError(f'Storage "{values.name}": {values.path.protocol}:// storages need "format: deduplicated"')

        if values.format == 'deduplicated' and not values.encryption_password:
            raise ValueError(f'Storage "{values.name}": deduplicated storages need an "encryption_password"')

        if values.format == 'plain' and values.encryption_password:
            raise ValueError(f'Storage "{values.name}": "encryption_password" only applies to deduplicated storages')

        return values
