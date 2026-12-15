import copy
import pathlib
import pytest
import yaml
from pydantic import ValidationError
from usbackup.models.path import PathModel
from usbackup.models.usbackup import UsBackupModel

CONFIG = {
    'sources': [
        {'name': 'web', 'host': 'root@web.example.com', 'handlers': [{'handler': 'files', 'limit': ['/etc']}]},
        {'name': 'nas', 'host': 'root@192.0.2.10:2222', 'handlers': [{'handler': 'zfs_datasets'}]},
    ],
    'storages': [
        {'name': 'local', 'path': '/backup'},
        {'name': 'offsite', 'path': 'sftp://backup@offsite.example.com/backup', 'format': 'deduplicated', 'encryption_password': 'secret'},
    ],
    'jobs': [
        {'name': 'nightly', 'dest': 'local', 'retention_policy': {'daily': 7}},
        {'name': 'copy', 'type': 'replication', 'replicate': 'local', 'dest': 'offsite'},
    ],
}

def _config(section, index, values):
    config = copy.deepcopy(CONFIG)
    config[section][index].update(values)

    return config

def test_valid_config():
    config = UsBackupModel(**copy.deepcopy(CONFIG))

    assert config.sources[1].host.port == 2222
    assert config.storages[1].path.protocol == 'sftp'

def test_sample_config_is_valid():
    sample = pathlib.Path(__file__).parent.parent / 'config.sample.yml'

    UsBackupModel(**yaml.safe_load(sample.read_text()))

@pytest.mark.parametrize('section,index,values,error', [
    ('sources', 0, {'name': 'nas'}, 'Source names must be unique'),
    ('sources', 0, {'name': '../web'}, 'Invalid source name'),
    ('sources', 0, {'host': 'root:secret@web.example.com'}, 'use the "auth_secret" option'),
    ('sources', 0, {'host': 'localhost', 'auth_secret': 'secret'}, 'only applies to remote hosts'),
    ('sources', 0, {'handlers': [{'handler': 'unknown'}]}, 'Inexistent handler'),
    ('sources', 0, {'handlers': [{'handler': 'zfs_datasets'}, {'handler': 'zfs_datasets'}]}, 'Handlers used more than once'),
    ('sources', 0, {'handlers': [{'handler': 'files', 'limit': ['/etc'], 'mode': 'full'}]}, '"mode" was renamed to "format"'),
    ('sources', 0, {'handlers': [{'handler': 'proxmox_vms', 'format': 'deduplicated', 'compress': 'zstd'}]}, 'dumps are stored uncompressed'),
    ('storages', 0, {'encryption_password': 'secret'}, 'only applies to deduplicated storages'),
    ('storages', 1, {'encryption_password': None}, 'need an "encryption_password"'),
    ('storages', 1, {'format': 'plain', 'encryption_password': None}, 'need "format: deduplicated"'),
    ('storages', 1, {'path': 's3://KEYID@s3.example.com/bucket'}, 'must be set together'),
    ('jobs', 0, {'dest': 'unknown'}, 'inexistent destination storage'),
    ('jobs', 0, {'dest': 'offsite'}, 'Backups need a plain local storage'),
    ('jobs', 0, {'limit': ['unknown']}, 'inexistent sources'),
    ('jobs', 0, {'sources_retention_policy': {'unknown': {'daily': 1}}}, 'inexistent sources'),
    ('jobs', 0, {'bwlimit': 100}, 'only applies to replication and verify jobs'),
    ('jobs', 0, {'slices': 12}, 'only applies to verify jobs'),
    ('jobs', 0, {'type': 'verify', 'retention_policy': None}, 'need a "schedule"'),
    ('jobs', 0, {'type': 'verify', 'schedule': 'manual'}, 'retention_policy can\'t be used'),
    ('jobs', 1, {'type': 'verify', 'schedule': 'manual'}, 'replicate can\'t be used'),
    ('jobs', 0, {'type': 'verify', 'schedule': 'manual', 'retention_policy': None, 'slices': 0}, 'greater than or equal to 1'),
    ('jobs', 0, {'type': 'verify', 'schedule': 'manual', 'retention_policy': None, 'slices': 257}, 'less than or equal to 256'),
    ('jobs', 0, {'retension_policy': {'daily': 1}}, 'Extra inputs are not permitted'),
    ('jobs', 1, {'dest': 'local'}, 'cannot replicate to the same storage'),
    ('jobs', 1, {'replicate': 'offsite', 'dest': 'local'}, 'Replication sources must be plain local storages'),
])
def test_invalid_config_rejected(section, index, values, error):
    with pytest.raises(ValidationError, match=error):
        UsBackupModel(**_config(section, index, values))

def test_verify_job_valid():
    config = copy.deepcopy(CONFIG)
    config['jobs'].append({'name': 'check', 'type': 'verify', 'dest': 'offsite', 'schedule': '0 6 * * 0', 'slices': 12, 'bwlimit': 1000})

    assert UsBackupModel(**config).jobs[2].slices == 12

def test_replicas_next_to_backups_of_the_same_source_rejected():
    config = copy.deepcopy(CONFIG)
    config['storages'].append({'name': 'second', 'path': '/second'})
    config['jobs'].append({'name': 'mirror', 'type': 'replication', 'replicate': 'local', 'dest': 'second'})
    config['jobs'].append({'name': 'weekly', 'dest': 'second'})

    with pytest.raises(ValidationError, match='also backed up there'):
        UsBackupModel(**config)

@pytest.mark.parametrize('value,protocol,host,path', [
    ('/backup', 'local_fs', 'localhost', '/backup'),
    ('backup@nas.example.com:2222/backup', 'ssh', 'nas.example.com', '/backup'),
    ('ssh://nas.example.com/backup', 'ssh', 'nas.example.com', '/backup'),
    ('s3://s3.example.com/bucket/folder?region=eu-west-1', 's3', 's3.example.com', '/bucket/folder'),
])
def test_path_parsed(value, protocol, host, path):
    model = PathModel.model_validate(value)

    assert (model.protocol, model.host.host, model.path) == (protocol, host, path)

@pytest.mark.parametrize('value', ['backup', 'ftp://nas.example.com/backup', 'ssh://localhost/backup', 'sftp://nas.example.com/backup?region=eu-west-1'])
def test_invalid_path_rejected(value):
    with pytest.raises(ValidationError):
        PathModel.model_validate(value)
