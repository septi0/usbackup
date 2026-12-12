import asyncio
import contextlib
import logging
import pytest
from usbackup.handlers.backup.zfs_datasets import ZfsDatasetsHandler, ZfsDatasetsHandlerModel

DATASET = 'tank/data'
PREFIX = f'{DATASET}#usbackup-incremental-abcd1234-'
OTHER_BOOKMARK = f'{DATASET}#usbackup-incremental-ffff0000-v1'

class FakeHost:
    def __init__(self, bookmarks):
        self.bookmarks = bookmarks
        self.commands = []

    async def exec(self, cmd):
        self.commands.append(cmd)

        if cmd[:2] == ['zfs', 'list']:
            return '\n'.join(self.bookmarks if 'bookmark' in cmd else [DATASET])

        return ''

    @contextlib.asynccontextmanager
    async def cleanup(self, cmd):
        try:
            yield
        finally:
            self.commands.append(cmd)

class FakeWriter:
    id = 'abcd1234'
    version = 'v3'

    def __init__(self, parts, fail):
        self.previous_version = 'v2' if parts else None
        self.parts = parts
        self.fail = fail
        self.kept = []
        self.sent = []

    async def previous_files(self):
        return [f'tank_data.{part:03d}.zfs' for part in range(self.parts)] + ['tank_database.000.zfs'] * bool(self.parts)

    async def unchanged(self, name):
        self.kept.append(name)

    async def stream(self, cmd, name):
        if self.fail:
            raise RuntimeError('connection lost')

        self.sent.append((cmd, name))

def _backup(parts, bookmarks, *, fail=False):
    host, writer = FakeHost(bookmarks), FakeWriter(parts, fail)
    handler = ZfsDatasetsHandler(ZfsDatasetsHandlerModel(format='incremental'), host, logger=logging.getLogger('test'), writer=writer)

    with pytest.raises(RuntimeError) if fail else contextlib.nullcontext():
        asyncio.run(handler.backup())

    return host, writer

def test_chain_continues_from_the_previous_version():
    host, writer = _backup(2, [PREFIX + 'v1', PREFIX + 'v2', OTHER_BOOKMARK])
    [(cmd, name)] = writer.sent

    assert writer.kept == ['tank_data.000.zfs', 'tank_data.001.zfs']
    assert name == 'tank_data.002.zfs'
    assert cmd[cmd.index('-i') + 1] == PREFIX + 'v2'

def test_only_old_bookmarks_of_the_chain_are_removed():
    host, _ = _backup(2, [PREFIX + 'v1', PREFIX + 'v2', OTHER_BOOKMARK])

    assert [cmd[2] for cmd in host.commands if cmd[:2] == ['zfs', 'destroy'] and '#' in cmd[2]] == [PREFIX + 'v1']

@pytest.mark.parametrize('parts,bookmarks', [
    (0, []),
    # the bookmark of the previous version is gone
    (2, [PREFIX + 'v1']),
    # the chain is at its longest
    (30, [PREFIX + 'v2']),
])
def test_chain_starts_over(parts, bookmarks):
    _, writer = _backup(parts, bookmarks)
    [(cmd, name)] = writer.sent

    assert writer.kept == []
    assert name == 'tank_data.000.zfs'
    assert '-i' not in cmd

def test_failed_send_leaves_no_snapshot_or_bookmark():
    host, _ = _backup(2, [PREFIX + 'v2'], fail=True)

    assert host.commands[-1] == ['zfs', 'destroy', f'{DATASET}@usbackup-incremental-abcd1234-v3']
    assert not [cmd for cmd in host.commands if cmd[:2] == ['zfs', 'bookmark']]

@pytest.mark.parametrize('name,item', [
    ('tank_data.zfs', 'tank_data'),
    ('tank_data.007.zfs', 'tank_data'),
    ('tank_data.txt', None),
])
def test_item_of_a_stored_file(name, item):
    assert ZfsDatasetsHandler.file_item(name) == item
