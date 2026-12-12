import datetime
import logging
import pytest
from pydantic import ValidationError
from usbackup.models.job import JobModel
from usbackup.services.job import JobService

def _is_due(schedule, now):
    job = JobModel(name='nightly', dest='local', schedule=schedule)
    service = JobService(job, [], None, None, cleanup=None, datastore=None, notifier=None, logger=logging.getLogger('test'))

    return service.is_job_due(datetime.datetime.fromisoformat(now))

@pytest.mark.parametrize('schedule,now,due', [
    ('0 1 * * *', '2025-03-19 01:00', True),
    ('0 1 * * *', '2025-03-19 01:01', False),
    ('0 1 * * *', '2025-03-19 13:00', False),
    ('*/15 * * * *', '2025-03-19 10:45', True),
    ('*/15 * * * *', '2025-03-19 10:50', False),
    ('0 1,13 * * *', '2025-03-19 13:00', True),
    ('0 8-17 * * *', '2025-03-19 18:00', False),
    # steps of days count from 1
    ('0 1 */2 * *', '2025-03-03 01:00', True),
    ('0 1 */2 * *', '2025-03-04 01:00', False),
    # sunday is 0 or 7
    ('0 1 * * 0', '2025-03-16 01:00', True),
    ('0 1 * * 7', '2025-03-16 01:00', True),
    ('0 1 * * 1-5', '2025-03-16 01:00', False),
    # with both day fields set, either one is enough
    ('0 1 1 * 3', '2025-03-19 01:00', True),
    ('0 1 1 * 3', '2025-03-01 01:00', True),
    ('0 1 1 * 3', '2025-03-20 01:00', False),
    ('manual', '2025-03-19 01:00', False),
])
def test_job_due(schedule, now, due):
    assert _is_due(schedule, now) is due

@pytest.mark.parametrize('schedule', ['60 1 * * *', '0 24 * * *', '0 1 0 * *', '0 1 * 13 *', '0 1 * * 8', '*/0 * * * *', '0 17-8 * * *', '0 1 * *', 'daily'])
def test_invalid_schedule_rejected(schedule):
    with pytest.raises(ValidationError):
        JobModel(name='nightly', dest='local', schedule=schedule)
