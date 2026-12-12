import hashlib
import struct
import pytest
from usbackup.handlers.backup.proxmox_vms import VmaHeaders
from usbackup.libraries.stream_transform import StreamTransformError

HEADER_SIZE = 12288
EXTENT_HEADER = 512
BLOCK = 4096

def _with_md5(header, offset):
    header[offset:offset + 16] = hashlib.md5(header).digest()

    return bytes(header)

def _vma(uuid=b'a' * 16, extents=(3, 0, 20)):
    header = bytearray(HEADER_SIZE)
    header[:8] = b'VMA\0' + struct.pack('>I', 1)
    header[8:24] = uuid
    header[56:60] = struct.pack('>I', HEADER_SIZE)
    parts = [_with_md5(header, 32)]

    for number, blocks in enumerate(extents):
        extent = bytearray(EXTENT_HEADER)
        extent[:4] = b'VMAE'
        extent[6:8] = struct.pack('>H', blocks)
        extent[8:24] = uuid
        # each block info marks up to 16 stored blocks in its top 16 bits
        masks = [(1 << min(blocks - start, 16)) - 1 for start in range(0, blocks, 16)]

        for index, mask in enumerate(masks):
            extent[40 + index * 8:48 + index * 8] = struct.pack('>Q', mask << 48 | index)

        parts += [_with_md5(extent, 24), bytes([number + 1]) * blocks * BLOCK]

    return b''.join(parts)

def _transform(data, *, reverse=False, chunk=65536):
    transform = VmaHeaders(reverse=reverse)
    out = b''.join(transform.feed(data[start:start + chunk]) for start in range(0, len(data), chunk))
    transform.finish()

    return out

@pytest.mark.parametrize('chunk', [7, 512, 4096, 65536, 10 ** 6])
def test_restored_dump_is_identical(chunk):
    dump = _vma()
    stored = _transform(dump, chunk=chunk)

    assert stored != dump
    assert len(stored) == len(dump)
    assert _transform(stored, reverse=True, chunk=chunk) == dump

def test_only_the_archive_header_differs_between_dumps_of_the_same_data():
    first, second = _transform(_vma(uuid=b'a' * 16)), _transform(_vma(uuid=b'b' * 16))

    assert first[:HEADER_SIZE] != second[:HEADER_SIZE]
    assert first[HEADER_SIZE:] == second[HEADER_SIZE:]

@pytest.mark.parametrize('size', [0, 30, HEADER_SIZE - 1, HEADER_SIZE + 100, HEADER_SIZE + EXTENT_HEADER + 10, -1])
def test_cut_off_dump_rejected(size):
    with pytest.raises(StreamTransformError):
        _transform(_vma()[:size])

@pytest.mark.parametrize('position', [
    0,
    # archive header: uuid, checksum
    8, 32,
    # extent header: magic, block count, uuid, checksum, block info
    HEADER_SIZE, HEADER_SIZE + 7, HEADER_SIZE + 8, HEADER_SIZE + 24, HEADER_SIZE + 47,
])
def test_damaged_dump_rejected(position):
    dump = bytearray(_vma())
    dump[position] ^= 0xff

    with pytest.raises(StreamTransformError):
        _transform(bytes(dump))

def test_restoring_a_dump_that_was_not_transformed_rejected():
    with pytest.raises(StreamTransformError):
        _transform(_vma(), reverse=True)
