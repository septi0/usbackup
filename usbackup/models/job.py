import shlex
from typing import Literal
from pydantic import BaseModel, Field, ConfigDict, model_validator, field_validator
from usbackup.models.retention_policy import RetentionPolicyModel

# the most parts the data of a deduplicated storage can be read in
MAX_SLICES = 256
    
class JobModel(BaseModel):
    name: str
    type: Literal['backup', 'replication', 'verify'] = 'backup'
    dest: str
    limit: list[str] = []
    exclude: list[str] = []
    schedule: str = Field('0 0 * * *', pattern=r'^(manual|(\*|(\d+|\*\/\d+|\d+-\d+|\d+(,\d+)*))(\s+(\*|(\d+|\*\/\d+|\d+-\d+|\d+(,\d+)*))){4})$')
    retention_policy: RetentionPolicyModel | None = None
    sources_retention_policy: dict[str, RetentionPolicyModel] = {}
    notification_policy: Literal['never', 'always', 'on-failure'] = 'always'
    concurrency: int = Field(1, ge=1)
    bwlimit: int | None = Field(None, ge=1)
    pre_run_cmd: list | None = None
    post_run_cmd: list | None = None
    replicate: str | None = None
    # a verify job reads one of this many parts per run, in turn
    slices: int = Field(1, ge=1, le=MAX_SLICES)

    model_config = ConfigDict(extra='forbid')

    def required_tools(self) -> dict[str, str]:
        """
        Tools run on the backup server because of this job, with the reason for each.
        """
        return {cmd[0]: f'job "{self.name}": {option}' for option, cmd in (('pre_run_cmd', self.pre_run_cmd), ('post_run_cmd', self.post_run_cmd)) if cmd}
    
    def select_sources(self, sources: list) -> list:
        """
        The sources this job works on: all of them, narrowed by limit and exclude.
        """
        if self.limit:
            sources = [source for source in sources if source.name in self.limit]
        
        return [source for source in sources if source.name not in self.exclude]
    
    @model_validator(mode='before')
    @classmethod
    def validate_before(cls, values):
        if 'pre_run_cmd' in values and isinstance(values['pre_run_cmd'], str):
            values['pre_run_cmd'] = shlex.split(values['pre_run_cmd'])
            
        if 'post_run_cmd' in values and isinstance(values['post_run_cmd'], str):
            values['post_run_cmd'] = shlex.split(values['post_run_cmd'])
            
        return values
    
    @field_validator('schedule', mode='after')
    @classmethod
    def validate_schedule(cls, schedule):
        if schedule == 'manual':
            return schedule

        # weekdays accept 7 as sunday, like cron
        limits = [('minute', 0, 59), ('hour', 0, 23), ('day', 1, 31), ('month', 1, 12), ('weekday', 0, 7)]
        
        for field, (name, minimum, maximum) in zip(schedule.split(), limits):
            for item in field.split(','):
                if item == '*':
                    continue
                
                if item.startswith('*/'):
                    if int(item[2:]) < 1:
                        raise ValueError(f'Invalid {name} step "{item}", the step must be at least 1')
                    
                    continue
                
                start, _, end = item.partition('-')
                values = [int(start), int(end)] if end else [int(start)]
                
                if any(value < minimum or value > maximum for value in values) or values[0] > values[-1]:
                    raise ValueError(f'Invalid {name} value "{item}", expected values between {minimum} and {maximum}')
        
        return schedule
    
    @field_validator('sources_retention_policy', mode='before')
    @classmethod
    def validate_sources_retention_policy(cls, sources_retention_policy):
        if not sources_retention_policy:
            raise ValueError('Sources retention policy must define at least one source')
        
        return sources_retention_policy
    
    @model_validator(mode='after')
    def validate_after(self):
        if self.type == 'replication':
            if not self.replicate:
                raise ValueError('For "replication" type jobs, the "replicate" field is mandatory (it should contain the name of a storage)')
            
            if self.replicate == self.dest:
                raise ValueError('Replication job cannot replicate to the same storage as the source')
        elif self.type == 'verify':
            # the default schedule would read everything every night
            if 'schedule' not in self.model_fields_set:
                raise ValueError('Verify jobs need a "schedule" (or "manual"), they read all the data they check')

            used = [option for option in ('replicate', 'retention_policy', 'sources_retention_policy') if option in self.model_fields_set]
            if used:
                raise ValueError(f'Verify jobs only read, {", ".join(used)} can\'t be used')
        elif self.bwlimit:
            raise ValueError('"bwlimit" only applies to replication and verify jobs, backups set it on their handlers')

        if self.type != 'verify' and 'slices' in self.model_fields_set:
            raise ValueError('"slices" only applies to verify jobs')
        
        excluded_sources = [name for name in self.sources_retention_policy if name in self.exclude]
        if excluded_sources:
            raise ValueError(f'Sources retention policy references sources excluded from the job: {", ".join(excluded_sources)}')
        
        if self.limit:
            unlisted_sources = [name for name in self.sources_retention_policy if name not in self.limit]
            if unlisted_sources:
                raise ValueError(f'Sources retention policy references sources missing from the job limit list: {", ".join(unlisted_sources)}')
        
        return self