# mypy: ignore-errors
"""Self-tests of the backfill fixture, on plain Dagster definitions with no Kedro project."""

from __future__ import annotations

import pytest

DEFS = """
import dagster as dg

daily = dg.DailyPartitionsDefinition(start_date="2024-01-01")


@dg.op
def record_key(context):
    return context.partition_key


@dg.job(partitions_def=daily)
def daily_job():
    record_key()


@dg.asset(partitions_def=daily)
def daily_asset(context):
    return context.partition_key


defs = dg.Definitions(assets=[daily_asset], jobs=[daily_job])
"""

KEYS = ["2024-01-01", "2024-01-02"]


@pytest.fixture
def defs_file(tmp_path):
    path = tmp_path / "backfill_fixture_defs.py"
    path.write_text(DEFS, encoding="utf-8")
    return path


def _assert_one_successful_run_per_key(runs):
    assert len(runs) == len(KEYS)
    assert all(run.is_success for run in runs)
    assert sorted(run.tags["dagster/partition"] for run in runs) == KEYS
    backfill_ids = {run.tags["dagster/backfill"] for run in runs}
    assert len(backfill_ids) == 1


@pytest.mark.integration
def test_job_backfill_gives_one_successful_run_per_key(backfill, defs_file):
    """A job backfill of two daily keys gives two successful runs with one key each and the backfill tag."""
    runs = backfill.run(defs_file, KEYS, job_name="daily_job")

    _assert_one_successful_run_per_key(runs)


@pytest.mark.integration
def test_asset_backfill_gives_one_successful_run_per_key(backfill, defs_file):
    """An asset backfill of a daily asset for two keys gives two successful runs with the backfill tag."""
    runs = backfill.run(defs_file, KEYS, asset_keys=["daily_asset"])

    _assert_one_successful_run_per_key(runs)


@pytest.mark.integration
@pytest.mark.parametrize(
    "selection", [{}, {"job_name": "daily_job", "asset_keys": ["daily_asset"]}], ids=["neither", "both"]
)
def test_backfill_needs_exactly_one_of_a_job_and_assets(backfill, defs_file, selection):
    """The fixture refuses a backfill that names neither or both of a job and assets."""
    with pytest.raises(ValueError, match="exactly one of job_name and asset_keys"):
        backfill.run(defs_file, KEYS, **selection)
