import asyncio
import logging
import pytest
from usbackup.exceptions import UsBackupRuntimeError
from usbackup.models.source import SourceModel
from usbackup.models.storage import StorageModel
from usbackup.services.plain_context import PlainContextService

VERSIONS = ['2025_03_01-01_00_00', '2025_03_02-01_00_00', '2025_03_02-13_00_00', '2025_03_04-01_00_00', '2025_03_05-01_00_00']

@pytest.fixture
def context(tmp_path):
    for name in [*VERSIONS, 'repositories', 'deleting-2025_02_01-01_00_00']:
        (tmp_path / 'web' / name).mkdir(parents=True)

    # the newest version is still being written
    (tmp_path / 'web' / 'latest').symlink_to(VERSIONS[3])

    return _context(tmp_path)

def _context(path):
    source = SourceModel(name='web', host='web.example.com', handlers=[{'handler': 'files', 'limit': ['/etc']}])

    return PlainContextService(source, StorageModel(name='local', path=str(path)), logger=logging.getLogger('test'))

def test_only_versions_are_listed_oldest_first(context):
    assert [version.version for version in asyncio.run(context.get_versions())] == VERSIONS

@pytest.mark.parametrize('name,version', [
    ('latest', VERSIONS[3]),
    ('2025-03-01', VERSIONS[0]),
    (VERSIONS[2], VERSIONS[2]),
])
def test_version_found(context, name, version):
    assert asyncio.run(context.resolve_version(name)).version == version

@pytest.mark.parametrize('name,error', [
    ('2025-03-02', f'has 2 versions, pick one by name: {VERSIONS[1]}, {VERSIONS[2]}'),
    ('2025-03-03', f'the nearest are: {VERSIONS[2]}, {VERSIONS[3]}'),
    ('2025_01_01-00_00_00', 'not found'),
    (VERSIONS[4], 'is incomplete'),
])
def test_version_not_guessed(context, name, error):
    with pytest.raises(UsBackupRuntimeError, match=error):
        asyncio.run(context.resolve_version(name))

def test_handler_id_stays_the_same(tmp_path):
    # handlers name their bookmarks on the hosts with it, a different id starts every zfs chain over
    assert _context(tmp_path).handler_id('zfs_datasets') == '2c9baaaa'
