import asyncio
import datetime
import logging
from usbackup.models.path import PathModel
from usbackup.models.version import BackupVersionModel
from usbackup.services.version_writer import PlainVersionWriter

def version(tmp_path, name):
    (tmp_path / name / 'ftp').mkdir(parents=True)

    return BackupVersionModel(name, PathModel.model_validate(str(tmp_path / name)), datetime.datetime(2026, 1, 1))

def test_files_marks_the_ones_kept_from_the_previous_version(tmp_path):
    previous = version(tmp_path, 'previous')
    current = version(tmp_path, 'current')

    for name in ['kept', 'same', 'changed', 'full']:
        (tmp_path / 'previous' / 'ftp' / name).write_bytes(b'data')

    writer = PlainVersionWriter(current, previous, current.path.host, 'ftp', 'id', logger=logging.getLogger())

    async def write():
        assert await writer.unchanged('kept')
        assert not await writer.unchanged('changed', size=5)
        await writer.write('same', b'data', incremental=True)
        await writer.write('changed', b'other', incremental=True)
        await writer.write('full', b'data')
        await writer.write('new/./file', b'data', incremental=True)

    asyncio.run(write())

    assert writer.files == {'ftp/kept': True, 'ftp/same': True, 'ftp/changed': False, 'ftp/full': False, 'ftp/new/file': False}

def test_files_holds_only_the_spelling_the_file_system_kept(tmp_path):
    composed, decomposed = 'dir/\u00e4', 'dir/a\u0308'
    current = version(tmp_path, 'current')
    writer = PlainVersionWriter(current, None, current.path.host, 'ftp', 'id', logger=logging.getLogger())

    async def write():
        for name in [composed, decomposed, 'dir/\u00f6']:
            await writer.write(name, b'data')

    asyncio.run(write())

    # both are there on a file system that keeps them apart
    assert list(writer.files) == [f'ftp/{composed}', f'ftp/{decomposed}', 'ftp/dir/\u00f6']

    # what a file system that takes them for one name leaves
    (tmp_path / 'current' / 'ftp' / composed).unlink()

    assert list(writer.files) == [f'ftp/{decomposed}', 'ftp/dir/\u00f6']
