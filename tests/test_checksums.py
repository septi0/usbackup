import asyncio
import pytest
from usbackup.libraries.checksums import Checksums, ChecksumsError
from usbackup.models.path import PathModel

DIGEST = 'ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bb'

@pytest.mark.parametrize('name, line', [
    ('files/etc/hosts', f'{DIGEST}  files/etc/hosts\n'),
    # sha256sum escapes a name with a backslash or a newline and marks its line with a leading backslash
    ('files/b\\c', f'\\{DIGEST}  files/b\\\\c\n'),
    ('files/two\nlines', f'\\{DIGEST}  files/two\\nlines\n'),
])
def test_line_like_sha256sum(name, line):
    assert Checksums.line(name, bytes.fromhex(DIGEST)) == line

@pytest.mark.parametrize('name', ['files/etc/hosts', 'files/a b', 'files/b\\c', 'files/two\nlines', 'files/carriage\rreturn', 'files/\udcff'])
def test_parse_reads_back_line(name):
    assert list(Checksums.parse(Checksums.line(name, bytes.fromhex(DIGEST)))) == [(name, bytes.fromhex(DIGEST))]

def test_parse_reads_sha256sum_output():
    # newer sha256sum versions also escape a carriage return
    assert list(Checksums.parse(f'\\{DIGEST}  a\\rb\n{DIGEST}  c\n')) == [('a\rb', bytes.fromhex(DIGEST)), ('c', bytes.fromhex(DIGEST))]

@pytest.mark.parametrize('line', ['not a checksum', f'{DIGEST[:-1]}  short', f'{DIGEST}  '])
def test_parse_rejects_damaged_lines(line):
    with pytest.raises(ChecksumsError):
        list(Checksums.parse(line))

def test_compute_marks_unreadable_files(tmp_path):
    (tmp_path / 'a').write_bytes(b'a')
    (tmp_path / 'c').write_bytes(b'a')

    # a file sha256sum can't read has no line, the ones after it keep theirs
    assert asyncio.run(Checksums.compute(PathModel.model_validate(str(tmp_path)), ['a', 'b', 'c'])) == [bytes.fromhex(DIGEST), None, bytes.fromhex(DIGEST)]
