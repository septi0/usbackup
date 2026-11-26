from pydantic import BaseModel, ConfigDict

class HandlerBaseModel(BaseModel):
    handler: str
    
    model_config = ConfigDict(extra='forbid')
    
    def required_tools(self) -> dict[str, str]:
        """
        Tools run on the backup server because of this handler, with the reason for each.
        """
        return {}
