import pytest
from usbackup.libraries.rsync import Rsync

def test_parse_items_splits_files_from_stats():
    output = '\n'.join([
        '.d          ./',
        'cd+++++++++ srv/web/',
        '>f+++++++++ srv/web/new',
        '>f.st...... srv/web/changed',
        'cf...p..... srv/web/mode changed',
        'hf          srv/web/same',
        'hf+++++++++ srv/web/new hard link',
        '.f          srv/web/copied before',
        'hL          srv/web/link',
        '',
        'Number of files: 8 (reg: 6, dir: 1, link: 1)',
    ])
    stats, files = Rsync.parse_items(output)

    # only a file hard-linked as it is has the content of the previous one
    assert files == {'srv/web/new': False, 'srv/web/changed': False, 'srv/web/mode changed': False, 'srv/web/same': True, 'srv/web/new hard link': False, 'srv/web/copied before': False}
    assert stats.split('\n') == ['cd+++++++++ srv/web/', '>f+++++++++ srv/web/new', '>f.st...... srv/web/changed', 'cf...p..... srv/web/mode changed', 'hf+++++++++ srv/web/new hard link', '', 'Number of files: 8 (reg: 6, dir: 1, link: 1)']

@pytest.mark.parametrize('printed, name', [
    ('/srv/web/a', 'srv/web/a'),
    (' a ', ' a '),
    ('two\\#012lines', 'two\nlines'),
    # a backslash is escaped only where it would read as an escaped byte
    ('b\\c', 'b\\c'),
    ('b\\#134#012', 'b\\#012'),
    # in the C locale only some bytes of a character are escaped
    ('\udcc4\\#203', 'ă'),
    ('caf\\#351', 'caf\udce9'),
])
def test_parse_items_reads_names(printed, name):
    assert Rsync.parse_items(f'>f+++++++++ {printed}')[1] == {name: False}
