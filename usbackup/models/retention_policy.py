from pydantic import BaseModel, Field, ConfigDict, model_validator

class RetentionPolicyModel(BaseModel):
    last: int | None = Field(None, ge=1)
    hourly: int | None = Field(None, ge=1)
    daily: int | None = Field(None, ge=1)
    weekly: int | None = Field(None, ge=1)
    monthly: int | None = Field(None, ge=1)
    yearly: int | None = Field(None, ge=1)
    
    model_config = ConfigDict(extra='forbid')
    
    @model_validator(mode='after')
    def validate_after(self):
        if all(getattr(self, field) is None for field in type(self).model_fields):
            raise ValueError(f'Retention policy must define at least one of: {", ".join(type(self).model_fields)}')
        
        return self