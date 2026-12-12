import asyncio
import datetime
import logging
import pytest
from types import SimpleNamespace
from pydantic import ValidationError
from usbackup.models.retention_policy import RetentionPolicyModel
from usbackup.models.version import BackupVersionModel
from usbackup.services import runner
from usbackup.services.runner import Runner

# a wednesday
NOW = datetime.datetime(2025, 3, 19, 12, 0)

class FixedDatetime(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW

class FakeContext:
    def __init__(self, dates):
        self.versions = [BackupVersionModel(date.strftime('%Y-%m-%d %H:%M'), None, date) for date in dates]
        self.removed = []

    async def get_versions(self):
        return self.versions

    async def remove_version(self, version):
        self.removed.append(version.version)

def _prune(monkeypatch, policy, dates, **kwargs):
    monkeypatch.setattr(runner, 'datetime', SimpleNamespace(datetime=FixedDatetime))
    context = FakeContext(dates)
    asyncio.run(Runner(context, RetentionPolicyModel(**policy) if policy else None, cleanup=None, logger=logging.getLogger('test')).apply_retention_policy(**kwargs))

    return [version.version for version in context.versions if version.version not in context.removed]

def _nightly(days):
    return [NOW.replace(hour=1) - datetime.timedelta(days=day) for day in reversed(range(days))]

def test_daily_weekly_monthly_combined(monkeypatch):
    kept = _prune(monkeypatch, {'daily': 3, 'weekly': 2, 'monthly': 1}, _nightly(60))

    assert kept == ['2025-02-28 01:00', '2025-03-09 01:00', '2025-03-16 01:00', '2025-03-17 01:00', '2025-03-18 01:00', '2025-03-19 01:00']

def test_last_keeps_the_newest(monkeypatch):
    assert _prune(monkeypatch, {'last': 2}, _nightly(5)) == ['2025-03-18 01:00', '2025-03-19 01:00']

def test_daily_keeps_the_last_version_of_a_day(monkeypatch):
    dates = [datetime.datetime(2025, 3, day, hour) for day in (17, 18) for hour in (1, 13)]

    assert _prune(monkeypatch, {'daily': 5}, dates) == ['2025-03-17 13:00', '2025-03-18 13:00']

def test_yearly_keeps_the_last_version_of_a_year(monkeypatch):
    dates = [datetime.datetime(2023, 6, 1), datetime.datetime(2023, 12, 31), datetime.datetime(2024, 5, 1), datetime.datetime(2025, 1, 1)]

    assert _prune(monkeypatch, {'yearly': 5}, dates) == ['2023-12-31 00:00', '2024-05-01 00:00', '2025-01-01 00:00']

def test_week_is_not_split_at_new_year(monkeypatch):
    # monday 2024-12-30 and sunday 2025-01-05 are in the same week
    dates = [datetime.datetime(2024, 12, 30), datetime.datetime(2025, 1, 5), datetime.datetime(2025, 3, 19)]

    assert _prune(monkeypatch, {'weekly': 5}, dates) == ['2025-01-05 00:00', '2025-03-19 00:00']

def test_old_versions_survive_a_long_pause(monkeypatch):
    dates = [datetime.datetime(2024, 1, day) for day in (1, 2, 3)]

    assert _prune(monkeypatch, {'daily': 2}, dates) == ['2024-01-02 00:00', '2024-01-03 00:00']

@pytest.mark.parametrize('period', ['last', 'hourly', 'daily', 'weekly', 'monthly', 'yearly'])
def test_newest_version_is_always_kept(monkeypatch, period):
    assert _prune(monkeypatch, {period: 1}, _nightly(400))[-1] == '2025-03-19 01:00'

def test_dry_run_removes_nothing(monkeypatch):
    assert len(_prune(monkeypatch, {'last': 1}, _nightly(5), dry_run=True)) == 5

def test_no_policy_removes_nothing(monkeypatch):
    assert len(_prune(monkeypatch, None, _nightly(5))) == 5

@pytest.mark.parametrize('policy', [{}, {'daily': 0}, {'daily': -1}, {'fortnightly': 1}])
def test_invalid_policy_rejected(policy):
    with pytest.raises(ValidationError):
        RetentionPolicyModel(**policy)
