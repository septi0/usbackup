from pydantic import BaseModel, ConfigDict
from usbackup.models.path import PathModel

class StorageModel(BaseModel):
    name: str
    path: PathModel
    
    model_config = ConfigDict(extra='forbid')
    
    def required_tools(self) -> dict[str, str]:
        """
        Tools run on the backup server because of this storage, with the reason for each.
        """
        return {'sshpass': f'storage "{self.name}": host password'} if self.path.host.password else {}