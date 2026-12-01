from typing import ClassVar
from pydantic import BaseModel, ConfigDict, model_validator
from usbackup.libraries.snapshot_backends import backends

class HandlerBaseModel(BaseModel):
    handler: str
    # options renamed in a release, old name: new name, so configtest says what to change
    renamed: ClassVar[dict[str, str]] = {}

    model_config = ConfigDict(extra='forbid')

    @model_validator(mode='before')
    @classmethod
    def validate_renamed(cls, values):
        for old, new in cls.renamed.items():
            if isinstance(values, dict) and old in values:
                raise ValueError(f'"{old}" was renamed to "{new}"')

        return values

    @property
    def deduplicated(self) -> bool:
        """
        Whether the handler stores its data in the source's repository instead of the version folder.
        A handler that can do so overrides this from its own config.
        """
        return False

    def required_tools(self) -> dict[str, str]:
        """
        Tools run on the backup server because of this handler, with the reason for each.
        """
        if not self.deduplicated:
            return {}

        return {tool: f'{self.handler} handler: format deduplicated' for backend in backends['deduplicated'] for tool in backend.required_tools()}
