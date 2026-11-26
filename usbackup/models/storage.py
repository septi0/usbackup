import re
from pydantic import BaseModel, ConfigDict, model_validator
from usbackup.models.path import PathModel

class StorageModel(BaseModel):
    name: str
    path: PathModel
    auth_secret: str | None = None
    encryption_password: str | None = None

    model_config = ConfigDict(extra='forbid')

    def required_tools(self) -> dict[str, str]:
        """
        Tools run on the backup server because of this storage, with the reason for each.
        """
        tools = {'sshpass': f'storage "{self.name}": auth_secret'} if self.path.host.password and self.path.protocol in ('ssh', 'restic+sftp') else {}
        
        if self.path.is_restic:
            # versions are mounted at a fixed path in a private mount namespace, see Restic.backup
            tools.update({tool: f'storage "{self.name}": restic storage' for tool in ('restic', 'unshare', 'mount')})
        
        return tools

    @model_validator(mode='after')
    @classmethod
    def validate_after(cls, values):
        if values.auth_secret:
            if values.path.is_local:
                raise ValueError(f'Storage "{values.name}": "auth_secret" only applies to remote storages')

            values.path.host.password = values.auth_secret

        # restic reads s3 keys as a pair, a key id without its secret (or the other way around) can never log in
        if values.path.protocol == 'restic+s3' and bool(values.path.host.user) != bool(values.auth_secret):
            raise ValueError(f'Storage "{values.name}": the access key id (user in the path) and "auth_secret" must be set together')

        if values.path.is_restic and not values.encryption_password:
            raise ValueError(f'Storage "{values.name}": restic storages need an "encryption_password"')

        if not values.path.is_restic and values.encryption_password:
            raise ValueError(f'Storage "{values.name}": "encryption_password" only applies to restic storages')

        # a placeholder missing from secrets.env is kept as is, and would silently become the password
        if values.encryption_password and re.fullmatch(r'\$\{\w+\}', values.encryption_password):
            raise ValueError(f'Storage "{values.name}": "{values.encryption_password}" is not defined in secrets.env')

        return values
