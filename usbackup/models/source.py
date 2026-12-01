from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from usbackup.handlers import handler_model_factory
from usbackup.models.host import HostModel

class SourceModel(BaseModel):
    name: str
    host: HostModel
    auth_secret: str | None = None
    handlers: list
    
    model_config = ConfigDict(extra='forbid')
    
    @field_validator('name', mode='after')
    @classmethod
    def validate_name(cls, name):
        if name in ('', '.', '..') or '/' in name:
            raise ValueError(f'Invalid source name "{name}": it is used as a folder name, so it can\'t be empty, ".", ".." or contain "/"')
        
        return name
    
    def required_tools(self) -> dict[str, str]:
        """
        Tools run on the backup server because of this source, with the reason for each.
        """
        tools = {'sshpass': f'source "{self.name}": auth_secret'} if self.host.password else {}
        
        for handler in self.handlers:
            tools.update({tool: f'source "{self.name}": {reason}' for tool, reason in handler.required_tools().items()})
        
        return tools
    
    @field_validator('handlers', mode='after')
    @classmethod
    def validate_handlers(cls, handlers):
        parsed_values = []
        
        for i, handler in enumerate(handlers):
            if not 'handler' in handler:
                raise ValueError(f'Handler not specified')
            
            try:
                parsed_values.append(handler_model_factory('backup', handler['handler'], **handler))
            except ImportError as e:
                raise ValueError(f'Inexistent handler "{handler["handler"]}"')
        
        # each handler type has one folder of the version, two of a kind would write into it together
        names = [handler.handler for handler in parsed_values]
        repeated = sorted({name for name in names if names.count(name) > 1})
        
        if repeated:
            raise ValueError(f'Handlers used more than once: {", ".join(repeated)}. A source takes each handler once, use a second source for the same host')
        
        return parsed_values
    
    @model_validator(mode='after')
    @classmethod
    def validate_after(cls, values):
        if values.auth_secret:
            if values.host.local:
                raise ValueError(f'Source "{values.name}": "auth_secret" only applies to remote hosts')
            
            values.host.password = values.auth_secret
        
        return values