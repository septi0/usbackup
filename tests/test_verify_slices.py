import argparse
import logging
import pytest
from usbackup import parse_slice
from usbackup.libraries.datastore import Datastore
from usbackup.models.job import JobModel
from usbackup.models.storage import StorageModel
from usbackup.services.job import JobService

@pytest.mark.parametrize('value,parsed', [('1/1', (1, 1)), ('3/12', (3, 12)), ('12/12', (12, 12)), ('256/256', (256, 256))])
def test_slice_parsed(value, parsed):
    assert parse_slice(value) == parsed

@pytest.mark.parametrize('value', ['0/4', '5/4', '3', '3/', '/4', 'a/b', '-1/4', '1/257'])
def test_invalid_slice_rejected(value):
    with pytest.raises(argparse.ArgumentTypeError):
        parse_slice(value)

def _next_part(tmp_path, slices, last):
    datastore = Datastore(str(tmp_path / 'data.db'))

    if last is not None:
        datastore.set('verifications', {'offsite': {'web': {'slice': last}}})

    job = JobModel(name='check', type='verify', dest='offsite', schedule='manual', slices=slices)
    service = JobService(job, [], None, StorageModel(name='offsite', path='/backup'), cleanup=None, datastore=datastore, notifier=None, logger=logging.getLogger('test'))

    return service._next_part('web')

@pytest.mark.parametrize('slices,last,part', [
    # a source never verified starts with the first part
    (4, None, 1),
    (4, 1, 2),
    # after the last part the next cycle starts
    (4, 4, 1),
    (1, 1, 1),
    # fewer slices than when the last part was read
    (3, 5, 3),
])
def test_next_part(tmp_path, slices, last, part):
    assert _next_part(tmp_path, slices, last) == part
