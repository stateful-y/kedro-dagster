# mypy: ignore-errors

from __future__ import annotations

from kedro.framework.session import KedroSession
from kedro.framework.startup import bootstrap_project
from tests.scenarios.kedro_projects import (
    dagster_executors_config,
    dagster_schedules_config,
    make_jobs_config,
)

from kedro_dagster.config import (
    InProcessExecutorOptions,
    JobOptions,
    MultiprocessExecutorOptions,
    get_dagster_config,
)


def test_get_dagster_config_loads_and_parses(kedro_project_exec_filebacked_base):
    """Load dagster.yml and parse into executor/schedule maps, and jobs."""
    options = kedro_project_exec_filebacked_base
    project_path = options.project_path
    env = options.env

    bootstrap_project(project_path)
    session = KedroSession.create(project_path=project_path, env=env)
    context = session.load_context()

    dagster_config = get_dagster_config(context)

    expected_exec = dagster_executors_config()
    assert set(dagster_config.executors.keys()) == set(expected_exec.keys())
    assert isinstance(dagster_config.executors["seq"], InProcessExecutorOptions)
    assert isinstance(dagster_config.executors["multiproc"], MultiprocessExecutorOptions)
    EXPECTED_MAX_CONCURRENT = 2
    assert dagster_config.executors["multiproc"].max_concurrent == EXPECTED_MAX_CONCURRENT

    expected_sched = dagster_schedules_config()
    assert set(dagster_config.schedules.keys()) == set(expected_sched.keys())
    assert dagster_config.schedules["daily"].cron_schedule == expected_sched["daily"]["cron_schedule"]

    job_cfg = make_jobs_config(pipeline_name="__default__", executor="seq", schedule="daily")
    assert set(dagster_config.jobs.keys()) == set(job_cfg.keys())
    job: JobOptions = dagster_config.jobs["default"]
    assert job.pipeline.pipeline_name == "__default__"
    assert job.executor == "seq"
    assert job.schedule == "daily"


def _load_local_config(project_scenario_factory, name, base_block, local_block, block="partition_params"):
    """Load the dagster.yml of the `local` environment over a base file that sets `base_block`."""
    import yaml
    from tests.scenarios.project_factory import KedroProjectOptions

    jobs = {"default": {"pipeline": {"pipeline_name": "__default__"}}}
    options = project_scenario_factory(
        KedroProjectOptions(env="local", dagster={"jobs": jobs, block: local_block}), project_name=name
    )
    base_file = options.project_path / "conf" / "base" / "dagster.yml"
    base_file.write_text(yaml.safe_dump({"jobs": jobs, block: base_block}), encoding="utf-8")
    bootstrap_project(options.project_path)
    context = KedroSession.create(project_path=options.project_path, env="local").load_context()
    return get_dagster_config(context)


def test_partition_params_of_the_environment_override_the_base_block(project_scenario_factory):
    """Task 6.1: a value set in conf/base is overridden by the block of conf/<env>."""
    config = _load_local_config(
        project_scenario_factory, "partition-params-override", {"key": "run_date"}, {"key": "day"}
    )
    assert config.partition_params.key == "day"


def test_environment_block_replaces_the_base_block_whole(project_scenario_factory):
    """Task 6.1: a field that the environment's block does not set takes its default, not the base value."""
    config = _load_local_config(
        project_scenario_factory, "partition-params-replace", {"key": "run_date"}, {"start": "window_start"}
    )
    assert config.partition_params.names == ("partition_key", "window_start", "partition_end")


def test_range_runs_of_the_environment_override_the_base_block(project_scenario_factory):
    """Task 11.1: a maximum set in conf/base is overridden by the block of conf/<env>."""
    config = _load_local_config(
        project_scenario_factory, "range-runs-override", {"max_keys_per_run": 31}, {"max_keys_per_run": 7}, "range_runs"
    )
    assert config.range_runs.max_keys_per_run == 7


def test_range_runs_block_of_the_environment_drops_the_base_node_values(project_scenario_factory):
    """Task 11.1: an environment block that sets only the default replaces a base block with `nodes`."""
    config = _load_local_config(
        project_scenario_factory,
        "range-runs-replace",
        {"nodes": {"load_sales": {"max_keys_per_run": 90}}},
        {"max_keys_per_run": 14},
        "range_runs",
    )
    assert config.range_runs.max_keys_per_run == 14
    assert config.range_runs.nodes == {}
