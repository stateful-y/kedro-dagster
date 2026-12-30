# mypy: ignore-errors
"""Tests of Kedro projects with partitioned datasets, built from the scenario folders.

Each folder under `tests/scenarios/partitions/` holds the configuration files of one
project. The partitions how-to includes its examples from these folders, so the page
shows the files that the tests load and run.

The tests that add kedro-mlflow use the `mlflow_tracking` fixture. They run in the
sessions that install the `mlflow` extra, and are skipped in the others.
"""

from __future__ import annotations

import pickle
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import dagster as dg
import pandas as pd
import pytest
import yaml
from dagster._check import CheckError
from kedro.framework.hooks import hook_impl
from kedro.framework.session import KedroSession
from kedro.framework.startup import bootstrap_project
from kedro.io import DatasetError

from kedro_dagster import materialize
from kedro_dagster import translator as translator_module
from kedro_dagster.config import KedroDagsterConfig
from kedro_dagster.dagster import ScheduleCreator
from kedro_dagster.execution import execute_in_process
from kedro_dagster.nodes import NodeTranslator
from kedro_dagster.translator import KedroProjectTranslator
from kedro_dagster.utils import DAGSTER_VERSION, KEDRO_VERSION

from .scenarios.execution import execute_job, hook_names, hook_records, load_defs, mlflow_runs, pipeline_entry
from .scenarios.kedro_projects import options_from_scenario_folder, partition_scenario_folders
from .scenarios.project_factory import KedroProjectOptions

SCENARIO_FOLDERS = partition_scenario_folders()


def _load(options, translate_all=False):
    bootstrap_project(options.project_path)
    session = KedroSession.create(project_path=options.project_path, env=options.env)
    session.load_context()
    translator = KedroProjectTranslator(project_path=options.project_path, env=options.env)
    return translator.to_dagster(translate_all=translate_all)


@pytest.mark.parametrize("folder", SCENARIO_FOLDERS, ids=[folder.name for folder in SCENARIO_FOLDERS])
def test_scenario_folder_loads(folder, project_scenario_factory):
    """Each scenario folder loads, or fails with the start of the message in `expected_error.txt`."""
    options = project_scenario_factory(
        options_from_scenario_folder(folder), project_name=f"scenario-{folder.name.replace('_', '-')}"
    )
    expected_error = folder / "expected_error.txt"

    if expected_error.exists():
        with pytest.raises(Exception) as excinfo:
            _load(options)
        assert str(excinfo.value).startswith(expected_error.read_text(encoding="utf-8").strip())
    else:
        location = _load(options)
        declared = yaml.safe_load((folder / "dagster.yml").read_text(encoding="utf-8"))["jobs"]
        # Every job that the folder declares is built.
        assert set(location.named_jobs) == set(declared)


@pytest.mark.parametrize(
    "field",
    [
        {"catalog": {"raw": {"type": "MemoryDataset"}}},
        {"dagster": {"jobs": {}}},
        {"parameters": {}},
        {"pipeline_registry_py": "def register_pipelines(): ..."},
    ],
    ids=lambda field: next(iter(field)),
)
def test_scenario_folder_with_another_source_is_rejected(field, project_scenario_factory):
    """A scenario folder replaces the catalog, the Dagster configuration, the parameters and the registry."""
    options = KedroProjectOptions(scenario_folder=SCENARIO_FOLDERS[0], **field)
    with pytest.raises(ValueError, match="A scenario folder replaces"):
        project_scenario_factory(options, project_name="scenario-folder-with-another-source")


def test_scenario_folder_runs_with_mlflow(project_scenario_factory, mlflow_tracking, defs_writer, instance):
    """A job of a scenario folder, with kedro-mlflow added, runs and records its hooks and one MLflow run."""
    import mlflow

    options = project_scenario_factory(
        options_from_scenario_folder("unpartitioned_chain"), project_name="scenario-unpartitioned-chain-mlflow"
    )
    tracking_uri = mlflow_tracking(options)
    project = defs_writer(options.project_path, disable_plugins=False)

    try:
        result = execute_job(project, "report", instance)
    finally:
        while mlflow.active_run() is not None:
            mlflow.end_run()

    assert result.success
    assert (options.project_path / "data" / "08_reporting" / "report.csv").exists()
    assert hook_names(project) == [
        "before_pipeline_run",
        "before_node_run",
        "after_node_run",
        "before_node_run",
        "after_node_run",
        "after_pipeline_run",
    ]
    runs = mlflow_runs(tracking_uri)
    assert len(runs) == 1
    assert runs[0].info.status == "FINISHED"


LEGACY_REGISTRY = """
from kedro.pipeline import Pipeline, node


def identity(arg):
    return arg


def register_pipelines():
    etl = Pipeline([node(identity, "companies", "report", name="summarize")])
    legacy = Pipeline([node(identity, "legacy_in", "legacy_out", name="legacy_node")])
    return {"__default__": etl, "etl": etl, "legacy": legacy}
"""


def _partitioned_entry(path, partition, mapping=None):
    entry = {
        "type": "kedro_dagster.DagsterPartitionedDataset",
        "path": path,
        "dataset": {"type": "pandas.CSVDataset"},
        "partition": partition,
    }
    if mapping is not None:
        entry["partition_mapping"] = {"legacy_out": mapping}
    return entry


def _legacy_project(project_scenario_factory, name, legacy_in, legacy_out):
    catalog = {
        "companies": {"type": "pandas.CSVDataset", "filepath": "data/01_raw/companies.csv"},
        "report": {"type": "pandas.CSVDataset", "filepath": "data/08_reporting/report.csv"},
        "legacy_in": legacy_in,
        "legacy_out": legacy_out,
    }
    dagster = {"jobs": {"etl": {"pipeline": {"pipeline_name": "etl"}}}}
    options = KedroProjectOptions(catalog=catalog, dagster=dagster, pipeline_registry_py=LEGACY_REGISTRY)
    return project_scenario_factory(options, project_name=name)


STATIC_AB = {"type": "dagster.StaticPartitionsDefinition", "partition_keys": ["a", "b"]}
STATIC_EU_US = {"type": "dagster.StaticPartitionsDefinition", "partition_keys": ["eu", "us"]}
UNKNOWN_KEY_MAPPING = {
    "type": "dagster.StaticPartitionMapping",
    "downstream_partition_keys_by_upstream_partition_key": {"a": "eu", "z": "us"},
}


def test_daily_paris_read_into_weekly_utc_fails_with_translate_all(project_scenario_factory):
    """A node that no declared job selects is checked when every pipeline is translated."""
    paris = {"type": "dagster.DailyPartitionsDefinition", "start_date": "2024-01-01", "timezone": "Europe/Paris"}
    weekly = {"type": "dagster.WeeklyPartitionsDefinition", "start_date": "2024-01-07"}
    options = _legacy_project(
        project_scenario_factory,
        "translate-all-time-zones",
        _partitioned_entry("data/01_raw/legacy_in", paris),
        _partitioned_entry("data/02_intermediate/legacy_out", weekly),
    )
    with pytest.raises(ValueError) as excinfo:
        _load(options, translate_all=True)
    message = str(excinfo.value)
    for text in ("'legacy_node'", "'legacy_in'", "Weekly", "Europe/Paris"):
        assert text in message


def test_unknown_static_key_fails_with_translate_all(project_scenario_factory):
    """A static mapping that names an unknown key fails to load when its node is translated."""
    options = _legacy_project(
        project_scenario_factory,
        "translate-all-unknown-key",
        _partitioned_entry("data/01_raw/legacy_in", STATIC_AB, UNKNOWN_KEY_MAPPING),
        _partitioned_entry("data/02_intermediate/legacy_out", STATIC_EU_US),
    )
    with pytest.raises(ValueError) as excinfo:
        _load(options, translate_all=True)
    message = str(excinfo.value)
    for text in ("'legacy_node'", "'legacy_in'", "static 'eu', 'us'", "'z'"):
        assert text in message


def test_mapping_error_in_a_pipeline_that_is_not_translated(project_scenario_factory):
    """A registered pipeline that is not translated may hold a set with a mapping error."""
    options = _legacy_project(
        project_scenario_factory,
        "not-translated-unknown-key",
        _partitioned_entry("data/01_raw/legacy_in", STATIC_AB, UNKNOWN_KEY_MAPPING),
        _partitioned_entry("data/02_intermediate/legacy_out", STATIC_EU_US),
    )
    location = _load(options)
    assert "etl" in location.named_jobs


CHAIN_REGISTRY = """
from kedro.pipeline import Pipeline, node


def identity(arg):
    return arg


def register_pipelines():
    pipeline = Pipeline([
        node(identity, "raw_sales", "clean_sales", name="clean"),
        node(identity, "clean_sales", "scored_sales", name="score"),
    ])
    return {"__default__": pipeline}
"""


def test_job_over_two_keys_has_one_op_per_node(project_scenario_factory):
    """A job over a partitioned dataset with two keys holds one op per Kedro node, not one per key."""
    catalog = {
        name: _partitioned_entry(f"data/{name}", STATIC_EU_US) for name in ("raw_sales", "clean_sales", "scored_sales")
    }
    dagster = {"jobs": {"sales": {"pipeline": {"pipeline_name": "__default__"}}}}
    options = project_scenario_factory(
        KedroProjectOptions(catalog=catalog, dagster=dagster, pipeline_registry_py=CHAIN_REGISTRY),
        project_name="chain-of-two-keyed-nodes",
    )
    job = _load(options).named_jobs["sales"]
    assert sorted(node_def.name for node_def in job.all_node_defs) == ["clean", "score"]


DAILY = {"type": "dagster.DailyPartitionsDefinition", "start_date": "2024-01-01"}
WEEKLY = {"type": "dagster.WeeklyPartitionsDefinition", "start_date": "2024-01-07"}

SALES_REGISTRY = """
from kedro.pipeline import Pipeline, node


def identity(*args):
    return args[0]


def register_pipelines():
    sales = Pipeline([
        node(identity, "raw", "cleaned", name="clean"),
        node(identity, "cleaned", "scored", name="score"),
        node(identity, "scored", "summary", name="summarize"),
    ])
    legacy = Pipeline(LEGACY_NODES)
    return {"__default__": sales, "sales": sales, "legacy": legacy}
"""


def _sales_project(project_scenario_factory, name, catalog, jobs, legacy_nodes="[]", parameters=None):
    """Project with the pipeline `sales` (clean, score, summarize) and an optional pipeline `legacy`."""
    registry = SALES_REGISTRY.replace("LEGACY_NODES", legacy_nodes)
    options = KedroProjectOptions(
        catalog=catalog, dagster={"jobs": jobs}, parameters=parameters, pipeline_registry_py=registry
    )
    return project_scenario_factory(options, project_name=name)


def _csv(path):
    return {"type": "pandas.CSVDataset", "filepath": path}


SALES_JOB = {"sales": {"pipeline": {"pipeline_name": "sales"}}}


class TestJobPartitions:
    """Task 5.2: each declared job takes the partition definition of its nodes' group."""

    def test_daily_job(self, project_scenario_factory):
        catalog = {name: _partitioned_entry(f"data/{name}", DAILY) for name in ("raw", "cleaned", "scored", "summary")}
        options = _sales_project(project_scenario_factory, "job-daily", catalog, SALES_JOB)
        job = _load(options).named_jobs["sales"]
        assert job.partitions_def == dg.DailyPartitionsDefinition(start_date="2024-01-01")

    def test_unpartitioned_job(self, project_scenario_factory):
        catalog = {name: _csv(f"data/{name}.csv") for name in ("raw", "cleaned", "scored", "summary")}
        options = _sales_project(project_scenario_factory, "job-unpartitioned", catalog, SALES_JOB)
        assert _load(options).named_jobs["sales"].partitions_def is None

    def test_mixed_job_lists_every_group(self, project_scenario_factory):
        catalog = {
            "raw": _partitioned_entry("data/raw", DAILY),
            "cleaned": _partitioned_entry("data/cleaned", DAILY),
            "scored": _partitioned_entry("data/scored", WEEKLY),
            "summary": _csv("data/summary.csv"),
        }
        catalog["cleaned"]["partition_mapping"] = {"scored": {"type": "dagster.TimeWindowPartitionMapping"}}
        options = _sales_project(project_scenario_factory, "job-mixed", catalog, SALES_JOB)
        with pytest.raises(ValueError) as excinfo:
            _load(options)
        message = str(excinfo.value)
        assert message.startswith("Job 'sales' cannot run with one partition key:")
        rows = message.splitlines()[1:4]
        for label, node_name in (("Daily", "clean"), ("Weekly", "score"), ("no key", "summarize")):
            assert any(row.strip().startswith(label) and row.endswith(f": {node_name}") for row in rows)

    def test_two_static_definitions_with_no_mapping(self, project_scenario_factory):
        catalog = {
            "raw": _partitioned_entry("data/raw", STATIC_AB),
            "cleaned": _partitioned_entry("data/cleaned", STATIC_EU_US),
            "scored": _csv("data/scored.csv"),
            "summary": _csv("data/summary.csv"),
        }
        jobs = {"clean": {"pipeline": {"pipeline_name": "sales", "node_names": ["clean"]}}}
        options = _sales_project(project_scenario_factory, "job-two-static", catalog, jobs)
        with pytest.raises(ValueError) as excinfo:
            _load(options)
        message = str(excinfo.value)
        for text in ("'raw'", "'cleaned'", "declare a mapping"):
            assert text in message

    def test_job_that_selects_only_the_reader_of_an_in_memory_dataset(self, project_scenario_factory, mocker):
        catalog = {"raw": _partitioned_entry("data/raw", DAILY), "scored": _partitioned_entry("data/scored", DAILY)}
        jobs = {"store": {"pipeline": {"pipeline_name": "sales", "node_names": ["score"]}}}
        options = _sales_project(project_scenario_factory, "job-reader-only", catalog, jobs)
        to_dagster = mocker.spy(NodeTranslator, "to_dagster")
        with pytest.raises(ValueError) as excinfo:
            _load(options)
        message = str(excinfo.value)
        for text in ("Job 'store'", "'score'", "'clean'"):
            assert text in message
        to_dagster.assert_not_called()

    def test_groups_do_not_depend_on_the_declared_jobs(self, project_scenario_factory):
        catalog = {
            "raw": _partitioned_entry("data/raw", DAILY),
            "cleaned": _partitioned_entry("data/cleaned", DAILY),
            "scored": _csv("data/scored.csv"),
            "summary": _csv("data/summary.csv"),
        }
        both = {
            "clean": {"pipeline": {"pipeline_name": "sales", "node_names": ["clean"]}},
            "report": {"pipeline": {"pipeline_name": "sales", "node_names": ["score", "summarize"]}},
        }
        partitions = {}
        for label, jobs in (
            ("both", both),
            ("clean", {"clean": both["clean"]}),
            ("report", {"report": both["report"]}),
        ):
            options = _sales_project(project_scenario_factory, f"job-groups-{label}", catalog, jobs)
            partitions[label] = {name: job.partitions_def for name, job in _load(options).named_jobs.items()}
        assert partitions["clean"]["clean"] == partitions["both"]["clean"] == dg.DailyPartitionsDefinition("2024-01-01")
        assert partitions["report"]["report"] is partitions["both"]["report"] is None

    @pytest.mark.parametrize("translate_all", [False, True])
    @pytest.mark.parametrize("fetch_jobs", [0, 1, 2])
    def test_rule_8_warning_is_logged_once_for_any_number_of_jobs(
        self, project_scenario_factory, mocker, fetch_jobs, translate_all
    ):
        names = ("raw", "cleaned", "scored", "summary", "legacy_in", "legacy_out")
        catalog = {name: _csv(f"data/{name}.csv") for name in names}
        options = _sales_project(
            project_scenario_factory,
            f"job-rule-8-warning-{fetch_jobs}-{translate_all}".lower(),
            catalog,
            {f"fetch_{index}": {"pipeline": {"pipeline_name": "legacy"}} for index in range(fetch_jobs)},
            legacy_nodes='[node(identity, ["legacy_in", "params:partition_key"], "legacy_out", name="fetch")]',
            parameters={"partition_key": "all"},
        )
        warning = mocker.spy(translator_module.LOGGER, "warning")
        _load(options, translate_all)
        warnings = [call.args[0] for call in warning.call_args_list if "partition_params" in call.args[0]]
        assert len(warnings) == 1
        assert "'fetch'" in warnings[0]


class TestPipelinesThatAreNotTranslated:
    """Task 5.2: a registered pipeline that no declared job translates does not stop the project from loading."""

    CATALOG = {name: _csv(f"data/{name}.csv") for name in ("raw", "cleaned", "scored", "summary")}

    @pytest.mark.parametrize(
        ("case", "legacy_nodes", "extra_catalog"),
        [
            (
                "invalid-set",
                '[node(identity, "daily_in", "batch", name="fetch"), node(identity, "batch", "weekly_out", name="store")]',
                {
                    "daily_in": _partitioned_entry("data/daily_in", DAILY),
                    "weekly_out": _partitioned_entry("data/weekly_out", WEEKLY),
                },
            ),
            (
                "missing-parameter",
                '[node(identity, ["legacy_in", "params:partition_key"], "legacy_out", name="fetch")]',
                {},
            ),
            (
                "broken-entry",
                '[node(identity, "legacy_in", "archive", name="export"), node(identity, "archive", "copy", name="publish")]',
                {
                    "archive": _partitioned_entry(
                        "data/archive", {"type": "dagster.DailyPartitionsDefinition", "start_dte": "2024-01-01"}
                    )
                },
            ),
            (
                "range-tag",
                '[node(identity, "legacy_in", "legacy_out", name="fetch", tags=["kedro_dagster.range"])]',
                {},
            ),
        ],
    )
    def test_project_loads(self, project_scenario_factory, case, legacy_nodes, extra_catalog):
        options = _sales_project(
            project_scenario_factory,
            f"not-translated-{case}",
            {**self.CATALOG, **extra_catalog},
            SALES_JOB,
            legacy_nodes=legacy_nodes,
        )
        assert _load(options, translate_all=False).named_jobs["sales"].partitions_def is None

    @pytest.mark.parametrize(
        ("case", "legacy_nodes", "named"),
        [
            ("same-output", '[node(identity, "raw", "summary", name="summarize_legacy")]', "'summary'"),
            ("same-node-name", '[node(identity, "raw", "legacy_out", name="summarize")]', "summarize"),
        ],
    )
    def test_conflicting_pipeline_is_left_out(self, project_scenario_factory, mocker, case, legacy_nodes, named):
        """Kedro cannot add `legacy` to `sales`, so the grouping leaves it out with a warning."""
        options = _sales_project(
            project_scenario_factory, f"not-translated-{case}", self.CATALOG, SALES_JOB, legacy_nodes=legacy_nodes
        )
        warning = mocker.spy(translator_module.LOGGER, "warning")
        assert "sales" in _load(options).named_jobs
        calls = [call.args for call in warning.call_args_list if "left out" in call.args[0]]
        assert len(calls) == 1
        assert calls[0][1] == "legacy"
        assert named in str(calls[0][2])


@pytest.mark.parametrize(
    ("case", "summary", "texts"),
    [
        ("argument", {**_csv("data/summary.csv"), "save_ags": {}}, ("'summary'", "save_ags")),
        (
            "definition-kind",
            _partitioned_entry("data/summary", {"type": "dagster.MultiPartitionsDefinition"}),
            ("'summary'", "Supported kinds", "StaticPartitionsDefinition"),
        ),
    ],
)
def test_broken_entry_of_a_translated_pipeline_fails_loading(project_scenario_factory, case, summary, texts):
    """The dataset is not treated as in-memory: loading raises the error of its catalog entry."""
    catalog = {name: _csv(f"data/{name}.csv") for name in ("raw", "cleaned", "scored")}
    options = _sales_project(project_scenario_factory, f"broken-{case}", {**catalog, "summary": summary}, SALES_JOB)
    with pytest.raises(DatasetError) as excinfo:
        _load(options)
    for text in texts:
        assert text in str(excinfo.value)


FOUND_PIPELINE = """
from kedro.pipeline import Pipeline, node


def identity(arg):
    return arg


def create_pipeline(**kwargs):
    return Pipeline([node(identity, "raw", "cleaned", name="clean")])
"""

NAMESPACED_REGISTRY = """
from kedro.framework.project import find_pipelines
from kedro.pipeline import pipeline


def register_pipelines():
    eu = pipeline(find_pipelines()["sales"], namespace="eu")
    return {"__default__": eu, "eu": eu}
"""


def test_translate_all_translates_the_registered_namespaced_pipeline(project_scenario_factory):
    """With `translate_all`, the translated nodes are those of the registry, not those of `find_pipelines()`."""
    catalog = {
        "eu.raw": _partitioned_entry("data/eu/raw", DAILY),
        "eu.cleaned": _partitioned_entry("data/eu/cleaned", DAILY),
    }
    dagster = {"jobs": {"eu": {"pipeline": {"pipeline_name": "eu"}}}}
    options = project_scenario_factory(
        KedroProjectOptions(catalog=catalog, dagster=dagster, pipeline_registry_py=NAMESPACED_REGISTRY),
        project_name="translate-all-namespaced",
    )
    found = options.project_path / "src" / options.package_name / "pipelines" / "sales"
    found.mkdir(parents=True)
    (found.parent / "__init__.py").touch()
    (found / "__init__.py").write_text(FOUND_PIPELINE, encoding="utf-8")

    location = _load(options, translate_all=True)

    assert "eu__clean_set" in location.named_assets
    assert [op.name for op in location.named_assets["eu__clean_set"].node_def.node_defs] == ["eu__clean"]
    assert "clean" not in location.named_assets
    assert location.named_jobs["eu"].partitions_def == dg.DailyPartitionsDefinition("2024-01-01")


NAMESPACES_REGISTRY = """
from kedro.pipeline import Pipeline, node, pipeline


def identity(arg):
    return arg


def register_pipelines():
    base = Pipeline([node(identity, "raw", "cleaned", name="clean"), node(identity, "cleaned", "scored", name="score")])
    sales = pipeline(base, namespace="eu") + pipeline(base, namespace="us")
    return {"__default__": sales, "sales": sales}
"""

FACTORY_JOBS = {"{region}__sales": {"pipeline": {"pipeline_name": "sales", "node_namespaces": ["{region}"]}}}


def _namespaces_project(project_scenario_factory, name, us_scored):
    catalog = {
        f"{region}.{dataset}": _partitioned_entry(f"data/{region}/{dataset}", DAILY)
        for region in ("eu", "us")
        for dataset in ("raw", "cleaned", "scored")
    }
    catalog["us.scored"] = us_scored
    options = KedroProjectOptions(
        catalog=catalog, dagster={"jobs": FACTORY_JOBS}, pipeline_registry_py=NAMESPACES_REGISTRY
    )
    return project_scenario_factory(options, project_name=name)


class TestJobFactories:
    """Task 5.2: each job that a factory renders takes the partition definition of its own nodes."""

    def test_one_daily_job_per_namespace(self, project_scenario_factory):
        options = _namespaces_project(
            project_scenario_factory, "factory-daily", _partitioned_entry("data/us/scored", DAILY)
        )
        jobs = _load(options).named_jobs
        assert sorted(jobs) == ["eu__sales", "us__sales"]
        for job in jobs.values():
            assert job.partitions_def == dg.DailyPartitionsDefinition("2024-01-01")

    def test_rendered_job_that_spans_groups_is_named_in_the_error(self, project_scenario_factory):
        us_scored = _partitioned_entry("data/us/scored", WEEKLY)
        options = _namespaces_project(project_scenario_factory, "factory-spanning", us_scored)
        with pytest.raises(ValueError) as excinfo:
            _load(options)
        message = str(excinfo.value)
        assert "Job 'us__sales'" in message
        assert "{region}" not in message


class _ContextHooks:
    """Records the `after_context_created` and `after_catalog_created` calls of a run."""

    def __init__(self):
        self.calls = []

    @hook_impl
    def after_context_created(self, context):
        self.calls.append("after_context_created")

    @hook_impl
    def after_catalog_created(self, catalog):
        self.calls.append("after_catalog_created")


class TestLaunchWithoutKey:
    """Task 5.3: a run of a keyed job with no key fails before any pipeline hook fires."""

    @pytest.fixture
    def daily_project(self, project_scenario_factory, defs_writer):
        catalog = {name: _partitioned_entry(f"data/{name}", DAILY) for name in ("raw", "cleaned", "scored", "summary")}
        options = _sales_project(project_scenario_factory, "launch-without-key", catalog, SALES_JOB)
        project = defs_writer(options.project_path)
        definitions, kedro_runs = load_defs(project)
        context_hooks = _ContextHooks()
        sys.modules[project.defs_file.stem].translator._context._hook_manager.register(context_hooks)
        return SimpleNamespace(
            project=project, definitions=definitions, kedro_runs=kedro_runs, context_hooks=context_hooks
        )

    @staticmethod
    def _assert_message(message):
        assert "Job 'base__sales'" in message
        assert "A partition key is required" in message

    def test_run_through_the_executor_fails_in_dagster(self, daily_project, instance):
        result = execute_job(daily_project.project, "sales", instance)

        assert not result.success
        assert hook_names(daily_project.project) == []
        assert daily_project.context_hooks.calls == []
        assert not any(event.is_step_start for event in result.all_events)
        failure = next(event for event in result.all_events if event.is_run_failure)
        self._assert_message(failure.event_specific_data.error.to_string())

    @pytest.mark.parametrize("raise_on_error", [True, False])
    def test_helper_raises_before_any_run_is_created(self, daily_project, instance, raise_on_error):
        job = daily_project.definitions.get_job("base__sales")

        with pytest.raises(ValueError) as excinfo:
            execute_in_process(job, daily_project.kedro_runs, instance=instance, raise_on_error=raise_on_error)

        self._assert_message(str(excinfo.value))
        assert instance.get_runs() == []
        assert hook_names(daily_project.project) == []
        assert daily_project.context_hooks.calls == []


PARTITION_SCENARIOS = Path(__file__).parent / "scenarios" / "partitions"
DYNAMIC_NAME = "sales_batches"
KINDS = {
    "static": ({"type": "dagster.StaticPartitionsDefinition", "partition_keys": ["eu", "us"]}, ["eu", "us"]),
    "daily": (None, ["2024-01-01", "2024-01-02"]),
    "dynamic": ({"type": "dagster.DynamicPartitionsDefinition", "name": DYNAMIC_NAME}, ["b1", "b2"]),
}
ALL_KINDS = pytest.mark.parametrize("kind", list(KINDS))


def _scenario_options(folder, definition=None):
    """Options of a scenario folder, with its daily definitions replaced by `definition` when given."""
    path = PARTITION_SCENARIOS / folder
    catalog = yaml.safe_load((path / "catalog.yml").read_text(encoding="utf-8"))
    if definition is not None:
        for entry in catalog.values():
            if entry.get("partition", {}).get("type") == "dagster.DailyPartitionsDefinition":
                entry["partition"] = definition
    parameters_file = path / "parameters.yml"
    return KedroProjectOptions(
        catalog=catalog,
        dagster=yaml.safe_load((path / "dagster.yml").read_text(encoding="utf-8")),
        parameters=yaml.safe_load(parameters_file.read_text(encoding="utf-8")) if parameters_file.exists() else None,
        pipeline_registry_py=(path / "pipeline_registry.py").read_text(encoding="utf-8"),
    )


class _RunRecorder:
    """Records the inputs of each node and the dataset hooks of a run."""

    def __init__(self):
        self.inputs = {}
        self.dataset_calls = []

    @hook_impl
    def before_node_run(self, node, inputs):
        self.inputs[node.name] = {name: self._describe(name, value) for name, value in inputs.items()}

    @staticmethod
    def _describe(name, value):
        """Parameters by value, partitioned inputs by their sorted keys, other data by type name."""
        if name.startswith("params:") or name == "parameters":
            return value
        return sorted(value) if isinstance(value, dict) else type(value).__name__

    @hook_impl
    def before_dataset_loaded(self, dataset_name, node):
        self.dataset_calls.append(("before_dataset_loaded", dataset_name, node.name))

    @hook_impl
    def before_dataset_saved(self, dataset_name, data, node):
        self.dataset_calls.append(("before_dataset_saved", dataset_name, node.name))


def _write_frame(path, frame):
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index=False)


def _write_partitions(project_path, folder, keys):
    for key in keys:
        _write_frame(project_path / folder / f"{key}.csv", pd.DataFrame({"amount": [1.0, 3.0, None]}))


def _files(project_path, folder):
    path = project_path / folder
    return sorted(file.name for file in path.iterdir()) if path.exists() else []


class _ScenarioRun:
    """Builds the project of a scenario folder, then runs its jobs in process.

    With `launch="assets"`, `run` materializes the node assets of the job through
    `kedro_dagster.materialize` instead (task 9.6), so the same test checks both runs.
    """

    def __init__(self, factory, defs_writer, instance, folder, kind="daily", options=None, launch="job"):
        definition, self.keys = KINDS[kind]
        name = f"run-{folder}-{kind}-{launch}".replace("_", "-")
        options = _scenario_options(folder, definition) if options is None else options
        self.path = factory(options, project_name=name).project_path
        self._defs_writer = defs_writer
        self.instance = instance
        self.kind = kind
        self.launch = launch

    def write_partitions(self, folder, keys=None):
        _write_partitions(self.path, folder, self.keys if keys is None else keys)

    def run(self, job, partition_key=None, register_keys=True, run_config=None, raise_on_error=True, tags=None):
        """Run a job of the project in process. Each run records its own node inputs and hooks.

        `tags` are the tags of the run, such as the two tags of a range run.
        """
        if not hasattr(self, "_definitions"):
            project = self._defs_writer(self.path)
            self._definitions, self._kedro_runs = load_defs(project)
            self._location = sys.modules[project.defs_file.stem].location
            self._hook_manager = sys.modules[project.defs_file.stem].translator._context._hook_manager
            if self.kind == "dynamic" and register_keys:
                self.instance.add_dynamic_partitions(DYNAMIC_NAME, self.keys)
        if hasattr(self, "recorder"):
            self._hook_manager.unregister(self.recorder)
        self.recorder = _RunRecorder()
        self._hook_manager.register(self.recorder)
        if self.launch == "assets":
            self.result = materialize(
                list(self._location.named_assets.values()),
                self._kedro_runs,
                resources=self._location.named_resources | {"io_manager": dg.fs_io_manager},
                selection=self.job_asset_keys(job),
                instance=self.instance,
                partition_key=partition_key,
                run_config=run_config,
                raise_on_error=raise_on_error,
                tags=tags,
            )
        else:
            self.result = execute_in_process(
                self._definitions.get_job(f"base__{job}"),
                self._kedro_runs,
                instance=self.instance,
                partition_key=partition_key,
                run_config=run_config,
                raise_on_error=raise_on_error,
                tags=tags,
            )
        assert self.result.success or not raise_on_error
        return self

    def job_asset_keys(self, job):
        """Return the keys of the node assets that hold a node of the job."""
        names = {node.name for node in self._kedro_runs.jobs[f"base__{job}"].pipeline.nodes}
        return [
            key
            for asset in self._kedro_runs.assets.values()
            if names & {node.name for node in asset.nodes}
            for key in asset.keys
        ]

    @property
    def materializations(self):
        return [
            ("/".join(event.asset_key.path), event.partition)
            for event in self.result.get_asset_materialization_events()
        ]


@pytest.fixture
def scenario(project_scenario_factory, defs_writer, instance, request):
    """Return a callable that builds the project of a scenario folder for a definition kind.

    An indirect parameter, `job` or `assets`, says how `_ScenarioRun.run` launches the run.
    """
    launch = getattr(request, "param", "job")

    def _build(folder, kind="daily", options=None):
        return _ScenarioRun(project_scenario_factory, defs_writer, instance, folder, kind, options, launch)

    return _build


@pytest.mark.parametrize("scenario", ["job", "assets"], indirect=True)
class TestKeyedRuns:
    """Task 5.4: a job of each node shape, run in process for one key.

    Task 9.6: each test also materializes the node assets of the job, with the same key,
    and checks the same files, node inputs and materializations.
    """

    @ALL_KINDS
    def test_per_key_node(self, scenario, kind):
        run = scenario("per_key_node", kind)
        run.write_partitions("data/01_raw/sales")
        key = run.keys[0]
        run.run("clean_sales", key)

        assert _files(run.path, "data/02_intermediate/sales") == [f"{key}.csv"]
        assert run.recorder.inputs == {"clean": {"raw_sales": [key]}}
        assert run.materializations == [("base/clean_sales", key)]
        assert ("before_dataset_loaded", "raw_sales", "clean") in run.recorder.dataset_calls
        assert ("before_dataset_saved", "clean_sales", "clean") in run.recorder.dataset_calls

    @pytest.mark.parametrize(
        ("folder", "kind", "key"),
        [
            ("static_schedule", "static", "eu"),
            ("static_per_key", "static", "eu"),
            ("daily_schedule", "daily", "2024-01-02"),
            ("weekly_schedule", "daily", "2024-01-07"),
        ],
    )
    def test_job_of_the_schedule_and_static_folders(self, scenario, folder, kind, key):
        run = scenario(folder, kind)
        run.write_partitions("data/01_raw/sales", [key])
        run.run("clean_sales", key)

        assert _files(run.path, "data/02_intermediate/sales") == [f"{key}.csv"]
        assert run.recorder.inputs == {"clean": {"raw_sales": [key]}}
        assert run.materializations == [("base/clean_sales", key)]

    def test_node_that_returns_two_keys_fails(self, scenario):
        """Task 5.7: a keyed run whose node returns two keys fails, writes no file and records no materialization."""
        options = _scenario_options("per_key_node")
        options.pipeline_registry_py = TWO_KEYS_REGISTRY
        run = scenario("per_key_node", options=options)
        run.write_partitions("data/01_raw/sales", ["2024-01-01"])
        run.run("clean_sales", "2024-01-01", raise_on_error=False)

        assert not run.result.success
        failure = next(event for event in run.result.all_events if event.is_step_failure)
        message = failure.step_failure_data.error.to_string()
        for text in ("'clean'", "'clean_sales'", "'2024-01-01'", "'2024-01-02'"):
            assert text in message
        assert _files(run.path, "data/02_intermediate/sales") == []
        assert run.materializations == []

    @ALL_KINDS
    def test_chain_of_per_key_nodes(self, scenario, kind):
        run = scenario("chain_of_per_key_nodes", kind)
        run.write_partitions("data/01_raw/sales")
        key = run.keys[0]
        run.run("score_sales", key)

        assert _files(run.path, "data/02_intermediate/sales") == [f"{key}.csv"]
        assert _files(run.path, "data/07_model_output/sales") == [f"{key}.csv"]
        assert run.recorder.inputs == {"clean": {"raw_sales": [key]}, "score": {"clean_sales": [key]}}
        assert run.materializations == [("base/clean_sales", key), ("base/scored_sales", key)]

    @ALL_KINDS
    def test_two_partitioned_inputs(self, scenario, kind):
        run = scenario("two_partitioned_inputs", kind)
        run.write_partitions("data/01_raw/sales")
        run.write_partitions("data/01_raw/prices")
        key = run.keys[0]
        run.run("revenue", key)

        assert _files(run.path, "data/03_primary/revenue") == [f"{key}.csv"]
        assert run.recorder.inputs == {"compute_revenue": {"sales": [key], "prices": [key]}}
        assert run.materializations == [("base/revenue", key)]

    @ALL_KINDS
    def test_extra_unpartitioned_input(self, scenario, kind):
        run = scenario("extra_unpartitioned_input", kind)
        run.write_partitions("data/01_raw/sales")
        _write_frame(run.path / "data/01_raw/exchange_rates.csv", pd.DataFrame({"rate": [0.5]}))
        key = run.keys[0]
        run.run("convert_sales", key)

        assert _files(run.path, "data/03_primary/converted_sales") == [f"{key}.csv"]
        assert run.recorder.inputs == {"convert": {"raw_sales": [key], "exchange_rates": "DataFrame"}}
        assert run.materializations == [("base/converted_sales", key)]

    def test_renamed_static_keys(self, scenario):
        run = scenario("renamed_static_keys")
        run.write_partitions("data/01_raw/sales", ["region_eu", "region_us"])
        run.run("clean_sales", "eu")

        assert _files(run.path, "data/02_intermediate/sales") == ["eu.csv"]
        assert run.recorder.inputs == {"clean": {"raw_sales": ["region_eu"]}}
        assert run.materializations == [("base/clean_sales", "eu")]

    @ALL_KINDS
    def test_two_outputs_with_one_definition(self, scenario, kind):
        run = scenario("two_outputs_one_definition", kind)
        run.write_partitions("data/01_raw/sales")
        key = run.keys[0]
        run.run("split_sales", key)

        assert _files(run.path, "data/02_intermediate/large_sales") == [f"{key}.csv"]
        assert _files(run.path, "data/02_intermediate/small_sales") == [f"{key}.csv"]
        assert run.recorder.inputs == {"split": {"raw_sales": [key]}}
        assert sorted(run.materializations) == [("base/large_sales", key), ("base/small_sales", key)]

    def test_weekly_job_reads_daily_data(self, scenario):
        run = scenario("weekly_reads_daily")
        week = [f"2024-01-{day:02d}" for day in range(7, 14)]
        run.write_partitions("data/02_intermediate/sales", ["2024-01-06", *week, "2024-01-14"])
        run.run("weekly_sales", "2024-01-07")

        assert _files(run.path, "data/03_primary/weekly_sales") == ["2024-01-07.csv"]
        assert run.recorder.inputs == {"aggregate": {"clean_sales": week}}
        assert run.materializations == [("base/weekly_sales", "2024-01-07")]

    @pytest.mark.parametrize(("key", "previous_days"), [("2024-01-01", []), ("2024-01-03", ["2024-01-02"])])
    def test_shifted_input(self, scenario, key, previous_days):
        run = scenario("shifted_input")
        days = ["2024-01-01", "2024-01-02", "2024-01-03"]
        run.write_partitions("data/01_raw/sales", days)
        run.write_partitions("data/01_raw/prices", days)
        run.run("revenue", key)

        assert _files(run.path, "data/03_primary/revenue") == [f"{key}.csv"]
        assert run.recorder.inputs == {"compute_revenue": {"sales": [key], "prices": previous_days}}
        assert run.materializations == [("base/revenue", key)]

    @ALL_KINDS
    def test_in_memory_output_read_by_a_second_node(self, scenario, kind):
        run = scenario("in_memory_output", kind)
        run.write_partitions("data/01_raw/sales")
        key = run.keys[0]
        run.run("score_sales", key)

        assert _files(run.path, "data/02_intermediate/sales") == [f"{key}.csv"]
        assert _files(run.path, "data/07_model_output/sales") == [f"{key}.csv"]
        assert run.recorder.inputs == {
            "clean": {"raw_sales": [key]},
            "score": {"clean_sales": [key], "sales_stats": [key]},
        }
        assert run.materializations == [("base/clean_sales", key), ("base/scored_sales", key)]

    @ALL_KINDS
    def test_run_scoped_output(self, scenario, kind):
        run = scenario("run_scoped_output", kind)
        run.write_partitions("data/01_raw/sales")
        key = run.keys[0]
        run.run("clean_sales", key)

        assert _files(run.path, "data/02_intermediate/sales") == [f"{key}.csv"]
        assert (run.path / "data/08_reporting/quality_report.csv").is_file()
        assert run.recorder.inputs == {"clean": {"raw_sales": [key]}}
        assert sorted(run.materializations) == [("base/clean_sales", key), ("base/quality_report", key)]

    @ALL_KINDS
    def test_writer_of_all_keys_in_a_job_with_no_key(self, scenario, kind):
        run = scenario("writer_of_all_keys", kind)
        archive = pd.DataFrame({"key": run.keys, "amount": [1.0, 2.0]})
        _write_frame(run.path / "data/01_raw/archive.csv", archive)
        run.run("split_archive", register_keys=False)

        assert _files(run.path, "data/01_raw/sales") == [f"{key}.csv" for key in run.keys]
        assert run.recorder.inputs == {"split_archive": {"archive": "DataFrame"}}
        # One event with no key marks the unpartitioned asset of the dataset as materialized,
        # and lists the written keys in its metadata.
        assert run.materializations == [("base/raw_sales", None)]
        latest = run.instance.get_latest_materialization_event(dg.AssetKey(["base", "raw_sales"]))
        assert latest.asset_materialization.partition is None
        assert latest.asset_materialization.metadata["written_keys"] == dg.MetadataValue.json(run.keys)
        if kind == "dynamic":
            assert run.instance.get_dynamic_partitions(DYNAMIC_NAME) == run.keys

    @ALL_KINDS
    def test_collector_in_a_job_with_no_key(self, scenario, kind):
        run = scenario("collector", kind)
        run.write_partitions("data/02_intermediate/sales")
        run.run("summarize_sales", register_keys=False)

        assert (run.path / "data/08_reporting/sales_summary.csv").is_file()
        assert run.recorder.inputs == {"summarize": {"clean_sales": run.keys}}
        assert run.materializations == [("base/sales_summary", None)]

    def test_marker_written_by_a_per_key_node(self, scenario):
        run = scenario("nothing_marker")
        run.write_partitions("data/01_raw/sales")
        run.run("publish_sales", "2024-01-01")

        assert _files(run.path, "data/08_reporting/published_sales") == ["2024-01-01.csv"]
        assert run.recorder.inputs == {
            "clean": {"raw_sales": ["2024-01-01"]},
            "publish": {"clean_sales": ["2024-01-01"], "sales_checked": "NoneType"},
        }
        assert sorted(run.materializations) == [
            ("base/clean_sales", "2024-01-01"),
            ("base/published_sales", "2024-01-01"),
            ("base/sales_checked", "2024-01-01"),
        ]

    def test_marker_written_in_a_job_with_no_key(self, scenario):
        run = scenario("nothing_marker")
        _write_frame(run.path / "data/01_raw/archive.csv", pd.DataFrame({"amount": [1.0]}))
        run.run("export_archive")

        assert (run.path / "data/08_reporting/archive_copy.csv").is_file()
        assert run.recorder.inputs == {"export": {"archive": "DataFrame"}}
        assert sorted(run.materializations, key=str) == [("base/archive_copy", None), ("base/archive_exported", None)]


def test_one_pipeline_split_into_a_keyed_job_and_a_collector_job(scenario):
    """`to_outputs` and `from_inputs` give the two groups of one Kedro pipeline a job each."""
    run = scenario("one_pipeline_two_jobs")
    run.write_partitions("data/01_raw/sales")
    for key in run.keys:
        run.run("clean_sales", key)
        assert run.recorder.inputs == {"clean": {"raw_sales": [key]}}

    run.run("summarize_sales")

    assert _files(run.path, "data/02_intermediate/sales") == [f"{key}.csv" for key in run.keys]
    assert run.recorder.inputs == {"summarize": {"clean_sales": run.keys}}
    assert pd.read_csv(run.path / "data/08_reporting/sales_summary.csv")["key"].tolist() == run.keys


def test_one_pipeline_in_one_job_fails_to_load(project_scenario_factory, defs_writer):
    """Without the split, the job holds a per-key node and a node with no key."""
    options = _scenario_options("one_pipeline_two_jobs")
    options.dagster = {"jobs": {"sales": {"pipeline": {"pipeline_name": "sales"}}}}
    path = project_scenario_factory(options, project_name="one-pipeline-one-job").project_path
    with pytest.raises(ValueError, match="cannot run with one partition key"):
        load_defs(defs_writer(path))


def test_weekly_job_reads_the_days_that_the_daily_job_wrote(scenario):
    """Task 5.5: the daily job writes seven days, then the weekly job reads them from its files."""
    run = scenario("daily_and_weekly_jobs")
    week = [f"2024-01-{day:02d}" for day in range(7, 14)]
    for index, day in enumerate(week):
        _write_frame(run.path / f"data/01_raw/sales/{day}.csv", pd.DataFrame({"amount": [float(index), None]}))
    for day in week:
        run.run("clean_sales", day)

    run.run("weekly_sales", "2024-01-07")

    assert _files(run.path, "data/02_intermediate/sales") == [f"{day}.csv" for day in week]
    assert run.recorder.inputs == {"aggregate": {"clean_sales": week}}
    weekly = pd.read_csv(run.path / "data/03_primary/weekly_sales/2024-01-07.csv")
    assert weekly["amount"].tolist() == [float(index) for index in range(7)]
    assert run.materializations == [("base/weekly_sales", "2024-01-07")]


@pytest.mark.integration
def test_backfill_of_a_daily_job_with_one_failing_key(project_scenario_factory, defs_writer, backfill):
    """Task 5.6: a backfill of four keys gives four runs, one of which fails, and the failed key reruns."""
    keys = ["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"]
    failing = "2024-01-03"
    options = project_scenario_factory(_scenario_options("per_key_node"), project_name="backfill-per-key-node")
    _write_partitions(options.project_path, "data/01_raw/sales", [key for key in keys if key != failing])
    project = defs_writer(options.project_path)

    runs = backfill.run(project.defs_file, keys, job_name="base__clean_sales")

    assert sorted(run.tags["dagster/partition"] for run in runs) == keys
    failed = [run.tags["dagster/partition"] for run in runs if run.status != dg.DagsterRunStatus.SUCCESS]
    assert failed == [failing]
    assert _files(options.project_path, "data/02_intermediate/sales") == [
        f"{key}.csv" for key in keys if key != failing
    ]
    assert hook_names(project).count("before_pipeline_run") == len(keys)
    # Task 7.1: each run of the backfill gets its own key and run id in the run params.
    before = [record for record in hook_records(project) if record["hook"] == "before_pipeline_run"]
    assert sorted(record["partition_key"] for record in before) == keys
    assert len({record["dagster_run_id"] for record in before}) == len(keys)

    _write_partitions(options.project_path, "data/01_raw/sales", [failing])
    rerun = execute_job(project, "clean_sales", backfill.instance, tags={"dagster/partition": failing})

    assert rerun.success
    assert _files(options.project_path, "data/02_intermediate/sales") == [f"{key}.csv" for key in keys]


TWO_KEYS_REGISTRY = """
from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    (key, load), = raw_sales.items()
    return {key: load(), "2024-01-02": load()}


def register_pipelines():
    return {"__default__": Pipeline([node(clean, "raw_sales", "clean_sales", name="clean")])}
"""


def test_failing_keyed_asset_run_writes_nothing(project_scenario_factory, defs_writer, instance):
    """Task 9.6: the scenario of task 4.5 fails in an asset run as in a job run."""
    options = _scenario_options("weekly_reads_daily")
    path = project_scenario_factory(options, project_name="asset-run-fails-weekly-reads-daily").project_path
    _write_partitions(path, "data/02_intermediate/sales", [f"2024-01-{day:02d}" for day in range(7, 12)])
    project = defs_writer(path)
    _, kedro_runs = load_defs(project)
    location = sys.modules[project.defs_file.stem].location

    result = materialize(
        list(location.named_assets.values()),
        kedro_runs,
        resources=location.named_resources | {"io_manager": dg.fs_io_manager},
        selection=[key for asset in kedro_runs.assets.values() for key in asset.keys],
        instance=instance,
        partition_key="2024-01-07",
        raise_on_error=False,
    )

    assert not result.success
    failure = next(event for event in result.all_events if event.is_step_failure)
    message = failure.step_failure_data.error.to_string()
    for text in ("'clean_sales'", "2 of them are missing", "'2024-01-12'", "'2024-01-13'"):
        assert text in message
    assert _files(path, "data/03_primary/weekly_sales") == []
    assert result.get_asset_materialization_events() == []


def test_writer_of_all_keys_registers_the_keys_of_a_dynamic_definition(scenario):
    """Task 5.9: the dynamic definition of the partitions how-to, run as the page describes it."""
    run = scenario("dynamic_batches")
    archive = pd.DataFrame({"batch": ["b1", "b1", "b2"], "amount": [1.0, None, 2.0]})
    _write_frame(run.path / "data/01_raw/batch_archive.csv", archive)

    run.run("split_batches")

    assert run.instance.get_dynamic_partitions("batches") == ["b1", "b2"]
    assert _files(run.path, "data/01_raw/batches") == ["b1.csv", "b2.csv"]
    assert run.recorder.inputs == {"split_batches": {"batch_archive": "DataFrame"}}

    run.run("clean_batches", "b1")

    assert _files(run.path, "data/02_intermediate/batches") == ["b1.csv"]
    assert run.recorder.inputs == {"clean": {"raw_batches": ["b1"]}}
    assert run.materializations == [("base/clean_batches", "b1")]


PRODUCER_REGISTRY = """
import pandas as pd
from kedro.pipeline import Pipeline, node


def fetch(*args):
    return {}


def register_pipelines():
    return {"__default__": Pipeline([node(fetch, INPUTS, "raw_sales", name="fetch")])}
"""


class TestPartitionParamNames:
    """Task 6.4: the project's partition parameter names decide which producers run per key."""

    @staticmethod
    def _job(project_scenario_factory, name, inputs, partition_params=None):
        dagster = {"jobs": {"fetch": {"pipeline": {"pipeline_name": "__default__"}}}}
        if partition_params is not None:
            dagster["partition_params"] = partition_params
        parameters = {
            "run_date": "2024-01-01",
            "partition_start": None,
            "partition_end": None,
            "fetch_options": {"run_date": "2024-01-01"},
        }
        options = KedroProjectOptions(
            catalog={"raw_sales": _partitioned_entry("data/01_raw/sales", DAILY)},
            dagster=dagster,
            parameters=parameters,
            pipeline_registry_py=PRODUCER_REGISTRY.replace("INPUTS", repr(inputs)),
        )
        return _load(project_scenario_factory(options, project_name=name)).named_jobs["fetch"]

    def test_renamed_key_parameter_makes_a_producer_keyed(self, project_scenario_factory):
        job = self._job(project_scenario_factory, "params-renamed-key", ["params:run_date"], {"key": "run_date"})
        assert job.partitions_def == dg.DailyPartitionsDefinition("2024-01-01")

    def test_parameter_group_input_does_not(self, project_scenario_factory):
        job = self._job(project_scenario_factory, "params-group", ["params:fetch_options"], {"key": "run_date"})
        assert job.partitions_def is None

    def test_start_and_end_parameters_make_a_producer_keyed(self, project_scenario_factory):
        job = self._job(
            project_scenario_factory, "params-start-end", ["params:partition_start", "params:partition_end"]
        )
        assert job.partitions_def == dg.DailyPartitionsDefinition("2024-01-01")


class TestPartitionParamChecks:
    """Task 6.3: load-time checks of the partition parameters that nodes declare."""

    LEGACY_CATALOG = {"legacy_in": _csv("data/legacy_in.csv"), "legacy_out": _csv("data/legacy_out.csv")}
    SALES_CATALOG = {name: _csv(f"data/{name}.csv") for name in ("raw", "cleaned", "scored", "summary")}

    @staticmethod
    def _assert_names(excinfo, *texts):
        message = str(excinfo.value)
        for text in texts:
            assert text in message

    def test_missing_parameter_of_a_job_node(self, project_scenario_factory):
        catalog = {
            **self.SALES_CATALOG,
            "legacy_in": _partitioned_entry("data/legacy_in", DAILY),
            "legacy_out": _partitioned_entry("data/legacy_out", DAILY),
        }
        options = _sales_project(
            project_scenario_factory,
            "params-missing-job",
            catalog,
            {"legacy": {"pipeline": {"pipeline_name": "legacy"}}},
            legacy_nodes='[node(identity, ["legacy_in", "params:partition_key"], "legacy_out", name="fetch")]',
        )
        with pytest.raises(ValueError) as excinfo:
            _load(options)
        self._assert_names(excinfo, "'fetch'", "'params:partition_key'", "not in the Kedro parameters")

    def test_missing_parameter_of_a_node_that_no_job_selects(self, project_scenario_factory):
        options = _sales_project(
            project_scenario_factory,
            "params-missing-translate-all",
            {**self.SALES_CATALOG, **self.LEGACY_CATALOG},
            SALES_JOB,
            legacy_nodes='[node(identity, ["legacy_in", "params:partition_key"], "legacy_out", name="fetch")]',
        )
        assert _load(options, translate_all=False).named_jobs["sales"].partitions_def is None
        with pytest.raises(ValueError) as excinfo:
            _load(options, translate_all=True)
        self._assert_names(excinfo, "'fetch'", "'params:partition_key'", "not in the Kedro parameters")

    def test_start_parameter_in_a_static_group(self, project_scenario_factory):
        catalog = {
            **self.SALES_CATALOG,
            "legacy_in": _partitioned_entry("data/legacy_in", STATIC_AB),
            "legacy_out": _partitioned_entry("data/legacy_out", STATIC_AB),
        }
        options = _sales_project(
            project_scenario_factory,
            "params-start-static",
            catalog,
            {"legacy": {"pipeline": {"pipeline_name": "legacy"}}},
            legacy_nodes='[node(identity, ["legacy_in", "params:partition_start"], "legacy_out", name="fetch")]',
            parameters={"partition_start": None},
        )
        with pytest.raises(ValueError) as excinfo:
            _load(options)
        self._assert_names(excinfo, "'fetch'", "'params:partition_start'", "static 'a', 'b'", "no time window")

    def test_end_parameter_in_a_dynamic_group_of_a_node_that_no_job_selects(self, project_scenario_factory):
        dynamic = {"type": "dagster.DynamicPartitionsDefinition", "name": "batches"}
        catalog = {
            **self.SALES_CATALOG,
            "legacy_in": _partitioned_entry("data/legacy_in", dynamic),
            "legacy_out": _partitioned_entry("data/legacy_out", dynamic),
        }
        options = _sales_project(
            project_scenario_factory,
            "params-end-dynamic",
            catalog,
            SALES_JOB,
            legacy_nodes='[node(identity, ["legacy_in", "params:partition_end"], "legacy_out", name="fetch")]',
            parameters={"partition_end": None},
        )
        with pytest.raises(ValueError) as excinfo:
            _load(options, translate_all=True)
        self._assert_names(excinfo, "'fetch'", "'params:partition_end'", "dynamic 'batches'", "no time window")


def _producer_options(registry_body, parameters, partition_params=None):
    """Options of the producer scenario with another node and other parameters."""
    options = _scenario_options("producer_of_one_key")
    options.parameters = parameters
    options.pipeline_registry_py = f"""
import pandas as pd
from kedro.pipeline import Pipeline, node

{registry_body}
"""
    if partition_params is not None:
        options.dagster["partition_params"] = partition_params
    return options


class TestPartitionParamValues:
    """Task 6.2: in a keyed run, the partition parameters receive the run's key and window."""

    KEY = "2024-01-02"

    @pytest.mark.parametrize("scenario", ["job", "assets"], indirect=True)
    def test_producer_of_one_key(self, scenario):
        run = scenario("producer_of_one_key").run("fetch_sales", self.KEY)

        assert _files(run.path, "data/01_raw/sales") == [f"{self.KEY}.csv"]
        assert run.recorder.inputs == {"fetch_sales": {"params:partition_key": self.KEY}}
        assert run.materializations == [("base/raw_sales", self.KEY)]

    def test_per_key_sink(self, scenario):
        run = scenario("per_key_sink")
        run.write_partitions("data/02_intermediate/sales", ["2024-01-01", self.KEY])
        run.run("publish_sales", self.KEY)

        assert run.recorder.inputs == {"publish": {"clean_sales": [self.KEY], "params:partition_key": self.KEY}}
        assert run.materializations == []

    @pytest.mark.parametrize("scenario", ["job", "assets"], indirect=True)
    def test_renamed_key_parameter(self, scenario):
        run = scenario("renamed_key_producer").run("fetch_sales", self.KEY)

        assert _files(run.path, "data/01_raw/sales") == [f"{self.KEY}.csv"]
        assert run.recorder.inputs == {"fetch_sales": {"params:run_date": self.KEY}}

    def test_start_and_end_of_a_daily_key(self, scenario):
        body = """
def fetch(partition_start, partition_end):
    return {partition_start[:10]: pd.DataFrame({"start": [partition_start], "end": [partition_end]})}


def register_pipelines():
    inputs = ["params:partition_start", "params:partition_end"]
    return {"__default__": Pipeline([node(fetch, inputs, "raw_sales", name="fetch_sales")])}
"""
        options = _producer_options(body, {"partition_start": None, "partition_end": None})
        run = scenario("producer_of_one_key", options=options).run("fetch_sales", self.KEY)

        assert _files(run.path, "data/01_raw/sales") == [f"{self.KEY}.csv"]
        assert run.recorder.inputs == {
            "fetch_sales": {
                "params:partition_start": "2024-01-02T00:00:00+00:00",
                "params:partition_end": "2024-01-03T00:00:00+00:00",
            }
        }

    def test_renamed_nested_name_as_exact_input_and_inside_its_group(self, scenario):
        body = """
def fetch(run_date, dates):
    return {run_date: pd.DataFrame({"lag": [dates["lag"]]})}


def register_pipelines():
    inputs = ["params:dates.run_date", "params:dates"]
    return {"__default__": Pipeline([node(fetch, inputs, "raw_sales", name="fetch_sales")])}
"""
        options = _producer_options(body, {"dates": {"run_date": "2024-01-01", "lag": 1}}, {"key": "dates.run_date"})
        run = scenario("producer_of_one_key", options=options).run("fetch_sales", self.KEY)

        assert _files(run.path, "data/01_raw/sales") == [f"{self.KEY}.csv"]
        assert run.recorder.inputs == {
            "fetch_sales": {"params:dates.run_date": self.KEY, "params:dates": {"run_date": self.KEY, "lag": 1}}
        }

    def test_whole_parameters_dictionary_keeps_its_absent_entries_absent(self, scenario):
        body = """
def clean(raw_sales, parameters):
    return {key: load() for key, load in raw_sales.items()}


def register_pipelines():
    return {"__default__": Pipeline([node(clean, ["raw_sales", "parameters"], "clean_sales", name="clean")])}
"""
        options = _scenario_options("per_key_node")
        options.parameters = {"partition_key": "all", "threshold": 2}
        options.pipeline_registry_py = f"from kedro.pipeline import Pipeline, node\n{body}"
        run = scenario("per_key_node", options=options)
        run.write_partitions("data/01_raw/sales", [self.KEY])
        run.run("clean_sales", self.KEY)

        assert _files(run.path, "data/02_intermediate/sales") == [f"{self.KEY}.csv"]
        assert run.recorder.inputs == {
            "clean": {"raw_sales": [self.KEY], "parameters": {"partition_key": self.KEY, "threshold": 2}}
        }

    def test_run_configuration_value_is_replaced_by_the_run_key(self, scenario):
        run = scenario("producer_of_one_key")
        run_config = {"ops": {"fetch_sales": {"config": {"params:partition_key": "2023-12-31"}}}}
        run.run("fetch_sales", self.KEY, run_config=run_config)

        assert _files(run.path, "data/01_raw/sales") == [f"{self.KEY}.csv"]
        assert run.recorder.inputs == {"fetch_sales": {"params:partition_key": self.KEY}}


class TestPartitionParamsWithNoKey:
    """Task 6.5: in a job with no key, the partition parameters keep their Kedro values."""

    def test_kedro_run_with_a_runtime_parameter(self, project_scenario_factory):
        """`kedro run --params partition_key=...` gives the value to the node, as for any Kedro parameter."""
        options = project_scenario_factory(_scenario_options("producer_of_one_key"), project_name="kedro-run-params")
        bootstrap_project(options.project_path)
        session = KedroSession.create(
            project_path=options.project_path, env=options.env, runtime_params={"partition_key": "2024-03-05"}
        )
        session.run()
        assert _files(options.project_path, "data/01_raw/sales") == ["2024-03-05.csv"]

    def test_parameters_keep_their_kedro_values_and_the_node_is_reported(self, scenario, mocker):
        options = KedroProjectOptions(
            catalog={"report": {"type": "pandas.CSVDataset", "filepath": "data/08_reporting/report.csv"}},
            dagster={"jobs": {"report": {"pipeline": {"pipeline_name": "__default__"}}}},
            parameters={"partition_key": "all", "partition_start": None, "partition_end": "2024-02-01"},
            pipeline_registry_py="""
import pandas as pd
from kedro.pipeline import Pipeline, node


def report(key, start, end):
    return pd.DataFrame({"key": [key], "start": [start], "end": [end]})


def register_pipelines():
    inputs = ["params:partition_key", "params:partition_start", "params:partition_end"]
    return {"__default__": Pipeline([node(report, inputs, "report", name="report")])}
""",
        )
        warning = mocker.spy(translator_module.LOGGER, "warning")
        run = scenario("producer_of_one_key", options=options).run("report")

        assert run.recorder.inputs == {
            "report": {
                "params:partition_key": "all",
                "params:partition_start": None,
                "params:partition_end": "2024-02-01",
            }
        }
        assert (run.path / "data/08_reporting/report.csv").exists()
        warnings = [call.args[0] for call in warning.call_args_list if "partition_params" in call.args[0]]
        assert len(warnings) == 1
        assert "'report'" in warnings[0]


RAISING_REGISTRY = """
from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    raise ValueError("clean failed on purpose")


def register_pipelines():
    return {"__default__": Pipeline([node(clean, "raw_sales", "clean_sales", name="clean")])}
"""


class TestPipelineHookRunParams:
    """Task 7.1: the run params of the pipeline hooks carry the key, the range and the run id."""

    KEY = "2024-01-02"
    NO_TAGS = {
        "partition_key": None,
        "partition_range_start": None,
        "partition_range_end": None,
        "dagster_backfill_id": None,
    }

    @staticmethod
    def _project(project_scenario_factory, defs_writer, folder):
        path = project_scenario_factory(
            _scenario_options(folder), project_name=f"run-params-{folder}".replace("_", "-")
        ).project_path
        _write_partitions(path, "data/01_raw/sales", ["2024-01-01", "2024-01-02"])
        _write_partitions(path, "data/02_intermediate/sales", ["2024-01-01", "2024-01-02"])
        return defs_writer(path)

    @staticmethod
    def _pipeline_records(project):
        return [record for record in hook_records(project) if "pipeline" in record["hook"]]

    def test_keyed_run_through_the_executor(self, project_scenario_factory, defs_writer, instance):
        project = self._project(project_scenario_factory, defs_writer, "per_key_node")

        result = execute_job(project, "clean_sales", instance, tags={"dagster/partition": self.KEY})

        assert result.success
        records = self._pipeline_records(project)
        assert [record["hook"] for record in records] == ["before_pipeline_run", "after_pipeline_run"]
        for record in records:
            assert (
                record.items()
                >= {
                    **pipeline_entry("__default__"),
                    **self.NO_TAGS,
                    "partition_key": self.KEY,
                    "dagster_run_id": result.run_id,
                }.items()
            )

    def test_keyed_run_through_the_helper(self, project_scenario_factory, defs_writer, instance):
        project = self._project(project_scenario_factory, defs_writer, "per_key_node")
        definitions, kedro_runs = load_defs(project)

        result = execute_in_process(
            definitions.get_job("base__clean_sales"), kedro_runs, instance=instance, partition_key=self.KEY
        )

        assert result.success
        records = self._pipeline_records(project)
        assert [record["hook"] for record in records] == ["before_pipeline_run", "after_pipeline_run"]
        for record in records:
            assert (
                record.items()
                >= {
                    **self.NO_TAGS,
                    "partition_key": self.KEY,
                    "dagster_run_id": result.run_id,
                }.items()
            )

    def test_failing_keyed_run_gives_the_key_to_on_pipeline_error(
        self, project_scenario_factory, defs_writer, instance
    ):
        """Task 7.2: the key has no stored input partition, so the node fails."""
        project = self._project(project_scenario_factory, defs_writer, "per_key_node")

        result = execute_job(project, "clean_sales", instance, tags={"dagster/partition": "2024-01-03"})

        assert not result.success
        records = self._pipeline_records(project)
        assert [record["hook"] for record in records] == ["before_pipeline_run", "on_pipeline_error"]
        assert (
            records[1].items()
            >= {
                **pipeline_entry("__default__"),
                **self.NO_TAGS,
                "partition_key": "2024-01-03",
                "dagster_run_id": result.run_id,
            }.items()
        )

    def test_node_that_raises_in_a_keyed_run(self, project_scenario_factory, defs_writer, instance):
        """Task 7.2: `on_node_error` fires for a node that raises, and its output is not saved."""
        options = _scenario_options("per_key_node")
        options.pipeline_registry_py = RAISING_REGISTRY
        path = project_scenario_factory(options, project_name="run-params-node-raises").project_path
        _write_partitions(path, "data/01_raw/sales", [self.KEY])
        project = defs_writer(path)

        result = execute_job(project, "clean_sales", instance, tags={"dagster/partition": self.KEY})

        assert not result.success
        node_records = [(record["hook"], record["node"]) for record in hook_records(project) if "node" in record]
        assert node_records == [("before_node_run", "clean"), ("on_node_error", "clean")]
        assert _files(path, "data/02_intermediate/sales") == []

    def test_run_with_no_key(self, project_scenario_factory, defs_writer, instance):
        project = self._project(project_scenario_factory, defs_writer, "collector")

        result = execute_job(project, "summarize_sales", instance)

        assert result.success
        before = self._pipeline_records(project)[0]
        assert before.items() >= {**pipeline_entry("__default__"), **self.NO_TAGS}.items()
        assert before["dagster_run_id"] == result.run_id


def test_pipeline_name_entry_follows_the_installed_kedro(project_scenario_factory, defs_writer, instance):
    """Task 7.1: `pipeline_names` from Kedro 1.2 on, `pipeline_name` before. Runs in every Kedro session."""
    path = project_scenario_factory(_scenario_options("collector"), project_name="pipeline-name-entry").project_path
    _write_partitions(path, "data/02_intermediate/sales", ["2024-01-01"])
    project = defs_writer(path)

    assert execute_job(project, "summarize_sales", instance).success
    before = hook_records(project)[0]
    if KEDRO_VERSION >= (1, 2, 0):
        assert before["pipeline_names"] == ["__default__"]
        assert "pipeline_name" not in before
    else:
        assert before["pipeline_name"] == "__default__"
        assert "pipeline_names" not in before


METRIC_REGISTRY = """
from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    (key, load), = raw_sales.items()
    frame = load()
    return {key: frame.dropna()}, float(frame["amount"].sum())


def check(sales_total):
    if sales_total != 4.0:
        raise ValueError(f"sales_total is {sales_total}")


def register_pipelines():
    return {
        "__default__": Pipeline([
            node(clean, "raw_sales", ["clean_sales", "sales_total"], name="clean"),
            node(check, "sales_total", None, name="check"),
        ])
    }
"""


def test_keyed_run_with_kedro_mlflow(project_scenario_factory, mlflow_tracking, defs_writer, instance):
    """Task 7.3: one MLflow run per key, tagged with the key, holding the metric of the per-key node."""
    import mlflow
    from mlflow.tracking import MlflowClient

    options = _scenario_options("per_key_node")
    options.catalog["sales_total"] = {"type": "kedro_mlflow.io.metrics.MlflowMetricDataset", "key": "sales_total"}
    options.pipeline_registry_py = METRIC_REGISTRY
    options = project_scenario_factory(options, project_name="keyed-run-mlflow")
    tracking_uri = mlflow_tracking(options)
    _write_partitions(options.project_path, "data/01_raw/sales", ["2024-01-02"])
    project = defs_writer(options.project_path, disable_plugins=False)

    try:
        result = execute_job(project, "clean_sales", instance, tags={"dagster/partition": "2024-01-02"})
    finally:
        while mlflow.active_run() is not None:
            mlflow.end_run()

    assert result.success
    assert sorted(event.step_key for event in result.all_events if event.is_step_success) == ["check", "clean"]
    (run,) = mlflow_runs(tracking_uri)
    assert run.data.tags["partition_key"] == "2024-01-02"
    assert run.data.tags["dagster_run_id"] == result.run_id
    history = MlflowClient(tracking_uri=tracking_uri).get_metric_history(run.info.run_id, "sales_total")
    assert [metric.value for metric in history] == [4.0]


UNREAD_METRIC_REGISTRY = METRIC_REGISTRY.replace('            node(check, "sales_total", None, name="check"),\n', "")


@pytest.mark.parametrize(
    ("registry", "is_asset"), [(UNREAD_METRIC_REGISTRY, True), (METRIC_REGISTRY, False)], ids=["unread", "read"]
)
def test_mlflow_metric_is_an_asset_only_when_no_node_reads_it(
    project_scenario_factory, mlflow_tracking, registry, is_asset
):
    """A metric that no node reads is an output of its writer's asset. A metric that a node reads is not.

    In both cases the asset graph holds only `clean`: `check` writes no asset output.
    """
    options = _scenario_options("per_key_node")
    options.catalog["sales_total"] = {"type": "kedro_mlflow.io.metrics.MlflowMetricDataset", "key": "sales_total"}
    options.pipeline_registry_py = registry
    options = project_scenario_factory(options, project_name=f"metric-asset-{'unread' if is_asset else 'read'}")
    mlflow_tracking(options)

    asset = _load(options).named_assets["clean_set"]

    assert (dg.AssetKey([options.env, "sales_total"]) in asset.keys) is is_asset
    assert [op.name for op in asset.node_def.node_defs] == ["clean"]


def test_materializing_an_unread_mlflow_metric_runs_its_writer_once(
    project_scenario_factory, mlflow_tracking, defs_writer, instance
):
    """Materializing the metric asset for one key runs `clean` once and logs the metric to MLflow."""
    import mlflow
    from mlflow.tracking import MlflowClient

    options = _scenario_options("per_key_node")
    options.catalog["sales_total"] = {"type": "kedro_mlflow.io.metrics.MlflowMetricDataset", "key": "sales_total"}
    options.pipeline_registry_py = UNREAD_METRIC_REGISTRY
    options = project_scenario_factory(options, project_name="metric-asset-materialized")
    tracking_uri = mlflow_tracking(options)
    _write_partitions(options.project_path, "data/01_raw/sales", ["2024-01-02"])
    project = defs_writer(options.project_path, disable_plugins=False)
    _, kedro_runs = load_defs(project)
    location = sys.modules[project.defs_file.stem].location
    metric_key = dg.AssetKey([options.env, "sales_total"])

    try:
        result = materialize(
            list(location.named_assets.values()),
            kedro_runs,
            resources=location.named_resources,
            selection=[key for asset in kedro_runs.assets.values() for key in asset.keys],
            instance=instance,
            partition_key="2024-01-02",
        )
    finally:
        while mlflow.active_run() is not None:
            mlflow.end_run()

    assert result.success
    assert [event.step_key for event in result.all_events if event.is_step_success] == ["clean_set.clean"]
    assert [event.asset_key for event in result.get_asset_materialization_events()].count(metric_key) == 1
    (run,) = mlflow_runs(tracking_uri)
    history = MlflowClient(tracking_uri=tracking_uri).get_metric_history(run.info.run_id, "sales_total")
    assert [metric.value for metric in history] == [4.0]


def _backfill_project(project_scenario_factory, defs_writer, name, mlflow_tracking=None):
    options = project_scenario_factory(_scenario_options("per_key_node"), project_name=name)
    tracking_uri = mlflow_tracking(options) if mlflow_tracking is not None else None
    _write_partitions(options.project_path, "data/01_raw/sales", ["2024-01-01", "2024-01-02", "2024-01-03"])
    project = defs_writer(options.project_path, disable_plugins=mlflow_tracking is None)
    project.tracking_uri = tracking_uri
    return project


@pytest.mark.integration
def test_backfill_runs_share_the_backfill_id(project_scenario_factory, defs_writer, backfill):
    """Task 7.4: both runs of a backfill get its id as `dagster_backfill_id`, a single launch gets `None`."""
    project = _backfill_project(project_scenario_factory, defs_writer, "backfill-id")

    runs = backfill.run(project.defs_file, ["2024-01-01", "2024-01-02"], job_name="base__clean_sales")
    single = execute_job(project, "clean_sales", backfill.instance, tags={"dagster/partition": "2024-01-03"})

    assert single.success
    backfill_id = runs[0].tags["dagster/backfill"]
    before = [record for record in hook_records(project) if record["hook"] == "before_pipeline_run"]
    assert {record["dagster_run_id"]: record["dagster_backfill_id"] for record in before} == {
        runs[0].run_id: backfill_id,
        runs[1].run_id: backfill_id,
        single.run_id: None,
    }


@pytest.mark.integration
def test_mlflow_runs_of_a_backfill_carry_the_backfill_id(
    project_scenario_factory, defs_writer, backfill, mlflow_tracking
):
    """Task 7.4: kedro-mlflow tags the MLflow runs of a backfill with its id, and not a single launch."""
    import mlflow

    project = _backfill_project(project_scenario_factory, defs_writer, "backfill-id-mlflow", mlflow_tracking)

    try:
        runs = backfill.run(project.defs_file, ["2024-01-01", "2024-01-02"], job_name="base__clean_sales")
        single = execute_job(project, "clean_sales", backfill.instance, tags={"dagster/partition": "2024-01-03"})
    finally:
        while mlflow.active_run() is not None:
            mlflow.end_run()

    backfill_id = runs[0].tags["dagster/backfill"]
    tags = {run.data.tags["dagster_run_id"]: run.data.tags for run in mlflow_runs(project.tracking_uri)}
    assert set(tags) == {runs[0].run_id, runs[1].run_id, single.run_id}
    assert tags[runs[0].run_id]["dagster_backfill_id"] == tags[runs[1].run_id]["dagster_backfill_id"] == backfill_id
    assert "dagster_backfill_id" not in tags[single.run_id]


def _job_with(partitions_def):
    @dg.op
    def noop():
        return None

    @dg.job(name="sales", partitions_def=partitions_def)
    def sales():
        noop()

    return sales


SIX_HOURS = dg.TimeWindowPartitionsDefinition(
    cron_schedule="0 */6 * * *", start="2024-01-01-00:00", fmt="%Y-%m-%d-%H:%M"
)
DAILY_DEF = dg.DailyPartitionsDefinition("2024-01-01")
HOURLY = dg.HourlyPartitionsDefinition("2024-01-01-00:00")
MONTHLY = dg.MonthlyPartitionsDefinition("2024-01-01")
WEEKLY_DEF = dg.WeeklyPartitionsDefinition("2024-01-01")
STATIC = dg.StaticPartitionsDefinition(["eu", "us"])
DYNAMIC = dg.DynamicPartitionsDefinition(name="sales_batches")


def _create_schedules(partitions_def, schedule, schedules=None):
    config = KedroDagsterConfig.model_validate({
        "schedules": schedules or {},
        "jobs": {"sales": {"pipeline": {"pipeline_name": "__default__"}, "schedule": schedule}},
    })
    return ScheduleCreator(dagster_config=config, named_jobs={"sales": _job_with(partitions_def)}).create_schedules()


def _scenario_schedule(project_scenario_factory, folder):
    options = project_scenario_factory(_scenario_options(folder), project_name=folder.replace("_", "-"))
    translator = KedroProjectTranslator(project_path=options.project_path, env=options.env)
    location = translator.to_dagster()
    return location.named_schedules["clean_sales"]


class TestSchedulesByDefinition:
    """Task 8.2: the schedule of a job depends on its partition definition."""

    def test_unpartitioned_job_with_a_cron(self):
        schedule = _create_schedules(None, {"cron_schedule": "0 1 * * *", "execution_timezone": "Europe/Paris"})[
            "sales"
        ]
        assert schedule.cron_schedule == "0 1 * * *"
        assert schedule.execution_timezone == "Europe/Paris"

    def test_daily_job_with_no_cron(self):
        schedule = _create_schedules(DAILY_DEF, {"description": "daily"})["sales"]
        assert schedule.cron_schedule == "0 0 * * *"
        assert schedule.description == "daily"

    @pytest.mark.parametrize(
        ("partitions_def", "schedule"),
        [
            pytest.param(None, {"cron_schedule": "0 1 * * *"}, id="unpartitioned"),
            pytest.param(DAILY_DEF, {}, id="daily"),
            pytest.param(STATIC, {"cron_schedule": "0 1 * * *"}, id="static"),
        ],
    )
    def test_metadata_is_kept(self, partitions_def, schedule):
        built = _create_schedules(partitions_def, {**schedule, "metadata": {"owner": "data-platform"}})["sales"]
        assert built.metadata == {"owner": dg.MetadataValue.text("data-platform")}

    @pytest.mark.parametrize(
        ("partitions_def", "schedule", "cron_schedule"),
        [
            pytest.param(HOURLY, {"minute_of_hour": 15}, "15 * * * *", id="hourly"),
            pytest.param(DAILY_DEF, {"minute_of_hour": 15, "hour_of_day": 3}, "15 3 * * *", id="daily"),
            pytest.param(
                WEEKLY_DEF, {"minute_of_hour": 15, "hour_of_day": 3, "day_of_week": 1}, "15 3 * * 1", id="weekly"
            ),
            pytest.param(
                MONTHLY, {"minute_of_hour": 15, "hour_of_day": 3, "day_of_month": 28}, "15 3 28 * *", id="monthly"
            ),
            pytest.param(SIX_HOURS, {}, "0 */6 * * *", id="six-hours"),
        ],
    )
    def test_accepted_offset_fields(self, partitions_def, schedule, cron_schedule):
        assert _create_schedules(partitions_def, schedule)["sales"].cron_schedule == cron_schedule

    def test_static_job_with_a_time_zone(self):
        schedule = _create_schedules(STATIC, {"cron_schedule": "0 1 * * *", "execution_timezone": "Europe/Paris"})[
            "sales"
        ]
        assert (schedule.cron_schedule, schedule.execution_timezone) == ("0 1 * * *", "Europe/Paris")

    def test_daily_job_with_hour_of_day(self, project_scenario_factory):
        schedule = _scenario_schedule(project_scenario_factory, "daily_schedule")
        assert schedule.cron_schedule == "0 2 * * *"

    def test_weekly_job_with_day_of_week(self, project_scenario_factory):
        schedule = _scenario_schedule(project_scenario_factory, "weekly_schedule")
        assert schedule.cron_schedule == "0 6 * * 1"
        assert schedule.execution_timezone == "Europe/Paris"

    def test_static_job_with_a_cron(self, project_scenario_factory):
        schedule = _scenario_schedule(project_scenario_factory, "static_schedule")
        assert schedule.cron_schedule == "0 3 * * *"

    @pytest.mark.parametrize(
        ("partitions_def", "schedule", "field"),
        [
            pytest.param(None, {"description": "nightly"}, "cron_schedule", id="unpartitioned-no-cron"),
            pytest.param(
                None, {"cron_schedule": "0 1 * * *", "hour_of_day": 2}, "hour_of_day", id="unpartitioned-offset"
            ),
            pytest.param(WEEKLY_DEF, {"day_of_month": 3}, "day_of_month", id="weekly-day-of-month"),
            pytest.param(HOURLY, {"day_of_week": 1}, "day_of_week", id="hourly-day-of-week"),
            pytest.param(MONTHLY, {"day_of_week": 1}, "day_of_week", id="monthly-day-of-week"),
            pytest.param(SIX_HOURS, {"minute_of_hour": 5}, "minute_of_hour", id="six-hours-minute-of-hour"),
            pytest.param(DAILY_DEF, {"cron_schedule": "0 1 * * *"}, "cron_schedule", id="daily-cron"),
            pytest.param(DAILY_DEF, {"execution_timezone": "Europe/Paris"}, "execution_timezone", id="daily-timezone"),
            pytest.param(DAILY_DEF, {"day_of_week": 1}, "day_of_week", id="daily-day-of-week"),
            pytest.param(STATIC, {"description": "nightly"}, "cron_schedule", id="static-no-cron"),
            pytest.param(STATIC, {"cron_schedule": "0 1 * * *", "hour_of_day": 2}, "hour_of_day", id="static-offset"),
            pytest.param(DYNAMIC, {"cron_schedule": "0 1 * * *"}, "schedule", id="dynamic"),
        ],
    )
    def test_fields_that_do_not_fit_the_definition(self, partitions_def, schedule, field):
        with pytest.raises(ValueError) as excinfo:
            _create_schedules(partitions_def, schedule)
        message = str(excinfo.value)
        assert "job 'sales'" in message.lower()
        assert f"`{field}`" in message

    def test_named_schedule_with_no_cron_for_an_unpartitioned_job(self):
        with pytest.raises(ValueError) as excinfo:
            _create_schedules(None, "nightly", schedules={"nightly": {"hour_of_day": 2}})
        message = str(excinfo.value)
        assert message.startswith("Schedule 'nightly' of job 'sales' has no `cron_schedule`.")

    def test_factory_job_that_shares_a_cron_schedule(self, project_scenario_factory):
        catalog = {f"eu.{name}": _partitioned_entry(f"data/eu/{name}", DAILY) for name in ("raw", "cleaned", "scored")}
        catalog |= {f"us.{name}": _csv(f"data/us/{name}.csv") for name in ("raw", "cleaned", "scored")}
        jobs = {"{region}__sales": {**FACTORY_JOBS["{region}__sales"], "schedule": "nightly"}}
        dagster = {"schedules": {"nightly": {"cron_schedule": "0 1 * * *"}}, "jobs": jobs}
        options = project_scenario_factory(
            KedroProjectOptions(catalog=catalog, dagster=dagster, pipeline_registry_py=NAMESPACES_REGISTRY),
            project_name="factory-shared-schedule",
        )
        with pytest.raises(ValueError) as excinfo:
            _load(options)
        message = str(excinfo.value)
        assert "job 'eu__sales'" in message
        assert "`cron_schedule`" in message
        assert "{region}" not in message


def _requested_keys(schedule, instance, when):
    context = dg.build_schedule_context(instance=instance, scheduled_execution_time=when)
    return [request.partition_key for request in schedule.evaluate_tick(context).run_requests]


class TestScheduleEvaluation:
    """Task 8.3: each tick of a partitioned schedule requests the keys of its definition."""

    def test_daily_schedule_requests_the_previous_day(self, project_scenario_factory, instance):
        schedule = _scenario_schedule(project_scenario_factory, "daily_schedule")
        when = datetime(2024, 1, 5, 2, tzinfo=ZoneInfo("UTC"))
        assert _requested_keys(schedule, instance, when) == ["2024-01-04"]

    def test_static_schedule_requests_one_run_per_key(self, project_scenario_factory, instance):
        schedule = _scenario_schedule(project_scenario_factory, "static_schedule")
        when = datetime(2024, 1, 5, 3, tzinfo=ZoneInfo("UTC"))
        assert _requested_keys(schedule, instance, when) == ["eu", "us"]

    def test_weekly_schedule_requests_the_previous_week(self, project_scenario_factory, instance):
        schedule = _scenario_schedule(project_scenario_factory, "weekly_schedule")
        # Monday 22 January 2024 at 06:00 in Paris, the time of the tick: the week that
        # started on Sunday 14 January has ended.
        assert (schedule.cron_schedule, schedule.execution_timezone) == ("0 6 * * 1", "Europe/Paris")
        when = datetime(2024, 1, 22, 6, tzinfo=ZoneInfo("Europe/Paris"))
        assert _requested_keys(schedule, instance, when) == ["2024-01-14"]

    def test_monthly_schedule_requests_the_previous_month(self, instance):
        schedule = _create_schedules(MONTHLY, {"day_of_month": 3})["sales"]
        assert (schedule.cron_schedule, schedule.execution_timezone) == ("0 0 3 * *", "UTC")
        when = datetime(2024, 3, 3, tzinfo=ZoneInfo("UTC"))
        assert _requested_keys(schedule, instance, when) == ["2024-02-01"]


RANGE_START_TAG = "dagster/asset_partition_range_start"
RANGE_END_TAG = "dagster/asset_partition_range_end"


def _range_tags(start, end):
    return {RANGE_START_TAG: start, RANGE_END_TAG: end}


def _range_failure(result):
    failure = next(event for event in result.all_events if event.is_run_failure)
    return failure.event_specific_data.error.to_string()


@pytest.fixture
def make_range_project(project_scenario_factory, defs_writer):
    """Build the project of the scenario folder `range_runs`, with its definitions file written."""

    def make(project_name, max_keys_per_run=None, executor=None):
        if max_keys_per_run is None:
            options = options_from_scenario_folder("range_runs")
        else:
            options = _scenario_options("range_runs")
            options.dagster["range_runs"]["max_keys_per_run"] = max_keys_per_run
        options = project_scenario_factory(options, project_name=project_name)
        project = defs_writer(options.project_path, **({"executor": executor} if executor else {}))
        definitions, kedro_runs = load_defs(project)
        return SimpleNamespace(project=project, definitions=definitions, kedro_runs=kedro_runs, options=options)

    return make


@pytest.fixture
def range_project(make_range_project):
    return make_range_project("range-runs")


REFUSED_JOB_RANGES = {
    "node-not-opted-in": ("audit_sales", "2024-01-01", "2024-01-03", ["'publish_audit'", "'kedro_dagster.range'"]),
    "range-above-maximum": ("load_sales", "2024-01-01", "2024-01-12", ["12 keys", "'load_sales'", "at most 10"]),
    "both-causes": (
        "audit_sales",
        "2024-01-01",
        "2024-01-12",
        ["'publish_audit'", "'kedro_dagster.range'", "12 keys", "'audit'", "at most 10"],
    ),
    "static-definition": ("clean_regions", "eu", "us", ["static 'eu', 'us'", "'clean_regions'", "time-window"]),
    "unpartitioned-job": ("summarize_sales", "2024-01-01", "2024-01-03", ["'summarize'", "no partition key"]),
    "start-after-end": ("load_sales", "2024-01-05", "2024-01-01", ["start comes after the end"]),
    "key-outside-the-definition": ("load_sales", "2023-12-30", "2024-01-02", ["'2023-12-30' is not a key"]),
    "two-keys-outside-the-definition": (
        "load_sales",
        "2023-12-30",
        "2023-12-31",
        ["'2023-12-30' and '2023-12-31' are not keys"],
    ),
}

REFUSED_ASSET_RANGES = {
    "node-not-opted-in": ("audit_set", "2024-01-01", "2024-01-03", ["'publish_audit'", "'kedro_dagster.range'"]),
    "range-above-maximum": ("measure_set", "2024-01-01", "2024-01-12", ["12 keys", "'score'", "at most 10"]),
    "unpartitioned-asset": ("summarize_set", "2024-01-01", "2024-01-03", ["'summarize'", "no partition key"]),
    "start-after-end": ("load_sales_set", "2024-01-05", "2024-01-01", ["start comes after the end"]),
    "static-definition": ("clean_regions_set", "eu", "us", ["static 'eu', 'us'", "'clean_regions'", "time-window"]),
    "key-outside-the-definition": ("load_sales_set", "2023-12-30", "2024-01-02", ["'2023-12-30' is not a key"]),
}
# Dagster before 1.12 refuses a range that starts before its definition when it creates the run,
# so the wrapped executor never sees it: `test_asset_range_before_the_definition_start` covers it.
WRAPPED_ASSET_RANGES = {
    name: case for name, case in REFUSED_ASSET_RANGES.items() if name != "key-outside-the-definition"
}


class TestRefusedRangeRuns:
    """Task 11.3: a range run that its nodes cannot run fails before any pipeline hook fires."""

    @pytest.mark.parametrize(("job", "start", "end", "texts"), REFUSED_JOB_RANGES.values(), ids=REFUSED_JOB_RANGES)
    def test_job_run_through_the_wrapped_executor(self, range_project, instance, job, start, end, texts):
        result = execute_job(range_project.project, job, instance, tags=_range_tags(start, end))

        assert not result.success
        message = _range_failure(result)
        for text in texts:
            assert text in message
        assert not any(event.is_step_start for event in result.all_events)
        assert hook_records(range_project.project) == []
        assert len(instance.get_runs()) == 1

    @pytest.mark.parametrize("raise_on_error", [True, False])
    @pytest.mark.parametrize(("job", "start", "end", "texts"), REFUSED_JOB_RANGES.values(), ids=REFUSED_JOB_RANGES)
    def test_job_run_through_execute_in_process(self, range_project, instance, job, start, end, texts, raise_on_error):
        with pytest.raises(ValueError) as error:
            execute_in_process(
                range_project.definitions.get_job(f"base__{job}"),
                range_project.kedro_runs,
                instance=instance,
                tags=_range_tags(start, end),
                raise_on_error=raise_on_error,
            )
        for text in texts:
            assert text in str(error.value)
        assert instance.get_runs() == []
        assert hook_records(range_project.project) == []

    @pytest.mark.parametrize(
        ("graph", "start", "end", "texts"), WRAPPED_ASSET_RANGES.values(), ids=WRAPPED_ASSET_RANGES
    )
    def test_asset_run_through_the_wrapped_executor(self, range_project, instance, graph, start, end, texts):
        result = dg.execute_job(
            range_project.project.repo.get_reconstructable_job("__ASSET_JOB"),
            instance=instance,
            asset_selection=list(range_project.kedro_runs.assets[graph].keys),
            tags=_range_tags(start, end),
            raise_on_error=False,
        )

        assert not result.success
        message = _range_failure(result)
        for text in texts:
            assert text in message
        assert not any(event.is_step_start for event in result.all_events)
        assert hook_records(range_project.project) == []

    def test_asset_range_before_the_definition_start(self, range_project, instance):
        """Dagster before 1.12 refuses the range when it creates the run, later versions leave it to the wrapper."""
        graph, start, end, texts = REFUSED_ASSET_RANGES["key-outside-the-definition"]
        launch = {
            "instance": instance,
            "asset_selection": list(range_project.kedro_runs.assets[graph].keys),
            "tags": _range_tags(start, end),
            "raise_on_error": False,
        }
        job = range_project.project.repo.get_reconstructable_job("__ASSET_JOB")

        if DAGSTER_VERSION < (1, 12):
            with pytest.raises(CheckError, match="before the partitions definition start"):
                dg.execute_job(job, **launch)
        else:
            result = dg.execute_job(job, **launch)
            assert not result.success
            message = _range_failure(result)
            for text in texts:
                assert text in message
            assert not any(event.is_step_start for event in result.all_events)
        assert hook_records(range_project.project) == []

    @pytest.mark.parametrize("raise_on_error", [True, False])
    @pytest.mark.parametrize(
        ("graph", "start", "end", "texts"), REFUSED_ASSET_RANGES.values(), ids=REFUSED_ASSET_RANGES
    )
    def test_asset_run_through_materialize(self, range_project, instance, graph, start, end, texts, raise_on_error):
        location = sys.modules[range_project.project.defs_file.stem].location
        with pytest.raises(ValueError) as error:
            materialize(
                list(location.named_assets.values()),
                range_project.kedro_runs,
                resources=location.named_resources,
                selection=list(range_project.kedro_runs.assets[graph].keys),
                instance=instance,
                tags=_range_tags(start, end),
                raise_on_error=raise_on_error,
            )
        for text in texts:
            assert text in str(error.value)
        assert instance.get_runs() == []
        assert hook_records(range_project.project) == []


def test_run_with_only_the_range_start_tag_has_no_key(range_project, instance):
    """A run needs both range tags to be a range run: with one of them, it is a run with no key."""
    with pytest.raises(ValueError, match="this run has no partition key"):
        execute_in_process(
            range_project.definitions.get_job("base__load_sales"),
            range_project.kedro_runs,
            instance=instance,
            tags={RANGE_START_TAG: "2024-03-03"},
        )
    assert instance.get_runs() == []
    assert hook_records(range_project.project) == []


class TestRangeRunOfSelectedNodes:
    """Task 11.3: a job range run is checked against the nodes it executes."""

    @pytest.mark.parametrize(
        ("selected", "present", "absent"),
        [
            (["publish_audit"], ["'publish_audit'", "'kedro_dagster.range'"], ["12 keys"]),
            (["audit"], ["12 keys", "'audit'", "at most 10"], ["'publish_audit'"]),
        ],
        ids=["untagged-node", "tagged-node"],
    )
    def test_execute_in_process_checks_the_selected_ops(self, range_project, instance, selected, present, absent):
        with pytest.raises(ValueError) as error:
            execute_in_process(
                range_project.definitions.get_job("base__audit_sales"),
                range_project.kedro_runs,
                instance=instance,
                op_selection=selected,
                tags=_range_tags("2024-01-01", "2024-01-12"),
            )
        for text in present:
            assert text in str(error.value)
        for text in absent:
            assert text not in str(error.value)

    def test_reexecution_of_the_tagged_step_runs_over_the_range(self, range_project, instance):
        _write_partitions(range_project.options.project_path, "data/02_intermediate/sales", THREE_DAYS)
        tags = _range_tags(THREE_DAYS[0], THREE_DAYS[-1])
        parent = execute_job(range_project.project, "audit_sales", instance, tags=tags)
        assert not parent.success

        job = range_project.project.repo.get_reconstructable_job("base__audit_sales")
        result = dg.execute_job(
            job,
            instance=instance,
            reexecution_options=dg.ReexecutionOptions(parent_run_id=parent.run_id, step_selection=["audit"]),
            tags=tags,
        )

        assert result.success
        assert [event.step_key for event in result.all_events if event.is_step_success] == ["audit"]
        # `audit_counts` is in memory: kedro_memory_io_manager stores it under the instance storage folder.
        stored = Path(instance.storage_directory()) / result.run_id / "audit" / "audit_counts.pickle"
        assert sorted(pickle.loads(stored.read_bytes())) == THREE_DAYS


THREE_DAYS = ["2024-03-03", "2024-03-04", "2024-03-05"]
THREE_DAY_WINDOW = {
    "params:partition_start": "2024-03-03T00:00:00+00:00",
    "params:partition_end": "2024-03-06T00:00:00+00:00",
}


class TestRangeRunParameters:
    """Task 11.5: the start and end parameters of a range run cover the whole range."""

    @pytest.mark.parametrize("scenario", ["job", "assets"], indirect=True)
    def test_exact_inputs_of_a_three_day_range(self, scenario):
        run = scenario("range_runs")
        # The days on both sides of the range are not read.
        run.write_partitions("data/01_raw/sales", ["2024-03-02", *THREE_DAYS, "2024-03-06"])
        run.run("load_sales", tags=_range_tags(THREE_DAYS[0], THREE_DAYS[-1]))

        assert run.recorder.inputs == {"load_sales": {"raw_sales": THREE_DAYS, **THREE_DAY_WINDOW}}

    @pytest.mark.parametrize("kedro_value", [None, "unset"])
    def test_key_entry_of_the_parameters_dictionary_keeps_its_kedro_value(self, scenario, kedro_value):
        options = _scenario_options("range_runs")
        options.parameters = {"partition_key": kedro_value, "partition_start": None, "partition_end": None}
        options.pipeline_registry_py = """
from kedro.pipeline import Pipeline, node


def clean(raw_sales, parameters):
    return {key: load() for key, load in raw_sales.items()}


def register_pipelines():
    clean_node = node(clean, ["raw_sales", "parameters"], "clean_sales", name="clean", tags=["kedro_dagster.range"])
    return {"__default__": Pipeline([clean_node]), "load": Pipeline([clean_node])}
"""
        options.dagster = {"jobs": {"load_sales": {"pipeline": {"pipeline_name": "load"}}}}
        run = scenario("range_runs", options=options)
        run.write_partitions("data/01_raw/sales", THREE_DAYS)
        run.run("load_sales", tags=_range_tags(THREE_DAYS[0], THREE_DAYS[-1]))

        assert run.recorder.inputs["clean"]["parameters"] == {
            "partition_key": kedro_value,
            "partition_start": "2024-03-03T00:00:00+00:00",
            "partition_end": "2024-03-06T00:00:00+00:00",
        }

    def test_run_params_of_the_pipeline_hooks(self, range_project, instance):
        _write_partitions(range_project.options.project_path, "data/01_raw/sales", THREE_DAYS)

        result = execute_job(
            range_project.project, "load_sales", instance, tags=_range_tags("2024-03-03", "2024-03-05")
        )

        assert result.success
        records = [record for record in hook_records(range_project.project) if "pipeline" in record["hook"]]
        assert [record["hook"] for record in records] == ["before_pipeline_run", "after_pipeline_run"]
        for record in records:
            assert (
                record.items()
                >= {
                    "partition_key": None,
                    "partition_range_start": "2024-03-03",
                    "partition_range_end": "2024-03-05",
                    "dagster_run_id": result.run_id,
                }.items()
            )


TEN_DAYS = [f"2024-03-{day:02d}" for day in range(1, 11)]
TEN_DAY_WINDOW = {
    "params:partition_start": "2024-03-01T00:00:00+00:00",
    "params:partition_end": "2024-03-11T00:00:00+00:00",
}
MULTIPROCESS_EXECUTOR = "with_kedro_hooks(dg.multiprocess_executor, location.kedro_runs)"


class TestRangeRuns:
    """Task 11.6: a range run computes the keys of its range in one call of each node."""

    @pytest.mark.parametrize("scenario", ["job", "assets"], indirect=True)
    def test_ten_days_in_one_run(self, scenario):
        run = scenario("range_runs")
        # The days on both sides of the range are not read.
        run.write_partitions("data/01_raw/sales", ["2024-02-28", "2024-02-29", *TEN_DAYS, "2024-03-11"])
        run.run("load_sales", tags=_range_tags(TEN_DAYS[0], TEN_DAYS[-1]))

        assert len(run.instance.get_runs()) == 1
        assert run.recorder.inputs == {"load_sales": {"raw_sales": TEN_DAYS, **TEN_DAY_WINDOW}}
        assert _files(run.path, "data/02_intermediate/sales") == [f"{day}.csv" for day in TEN_DAYS]
        report = pd.read_csv(run.path / "data" / "08_reporting" / "load_report.csv")
        assert report.to_dict("records") == [
            {
                "start": TEN_DAY_WINDOW["params:partition_start"],
                "end": TEN_DAY_WINDOW["params:partition_end"],
                "keys": 10,
            }
        ]
        # Ten events for the partitioned output, the run-scoped output and the marker (task 4.7).
        for asset in ("base/clean_sales", "base/load_report", "base/sales_loaded"):
            assert sorted(partition for name, partition in run.materializations if name == asset) == TEN_DAYS

    def test_range_of_one_day(self, range_project, instance):
        _write_partitions(range_project.options.project_path, "data/01_raw/sales", ["2024-03-03"])

        result = execute_job(
            range_project.project, "load_sales", instance, tags=_range_tags("2024-03-03", "2024-03-03")
        )

        assert result.success
        assert _files(range_project.options.project_path, "data/02_intermediate/sales") == ["2024-03-03.csv"]

    def test_asset_range_with_a_missing_day_writes_nothing(self, make_range_project, instance):
        built = make_range_project("range-missing-day")
        options = built.options
        _write_partitions(options.project_path, "data/01_raw/sales", [day for day in TEN_DAYS if day != "2024-03-05"])

        result = dg.execute_job(
            built.project.repo.get_reconstructable_job("__ASSET_JOB"),
            instance=instance,
            asset_selection=list(built.kedro_runs.assets["load_sales_set"].keys),
            tags=_range_tags(TEN_DAYS[0], TEN_DAYS[-1]),
            raise_on_error=False,
        )

        assert not result.success
        assert len(instance.get_runs()) == 1
        failure = next(event for event in result.all_events if event.is_step_failure)
        assert "'2024-03-05'" in failure.event_specific_data.error.to_string()
        assert _files(options.project_path, "data/02_intermediate/sales") == []
        assert not (options.project_path / "data" / "08_reporting" / "load_report.csv").exists()

    @pytest.mark.integration
    def test_asset_backfill_runs_at_most_the_maximum_per_run(self, make_range_project, backfill):
        built = make_range_project("range-asset-backfill", max_keys_per_run=7)
        options = built.options
        _write_partitions(options.project_path, "data/01_raw/sales", TEN_DAYS)

        runs = backfill.run(
            built.project.defs_file, TEN_DAYS, asset_keys=list(built.kedro_runs.assets["load_sales_set"].keys)
        )

        assert len(runs) == 2
        assert all(run.status == dg.DagsterRunStatus.SUCCESS for run in runs)
        ranges = sorted((run.tags[RANGE_START_TAG], run.tags[RANGE_END_TAG]) for run in runs)
        assert ranges == [("2024-03-01", "2024-03-07"), ("2024-03-08", "2024-03-10")]
        assert _files(options.project_path, "data/02_intermediate/sales") == [f"{day}.csv" for day in TEN_DAYS]

    @pytest.mark.integration
    def test_job_backfill_runs_one_key_per_run(self, make_range_project, backfill):
        built = make_range_project("range-job-backfill")
        _write_partitions(built.options.project_path, "data/01_raw/sales", TEN_DAYS[:3])

        runs = backfill.run(built.project.defs_file, TEN_DAYS[:3], job_name="base__load_sales")

        assert len(runs) == 3
        assert sorted(run.tags["dagster/partition"] for run in runs) == TEN_DAYS[:3]
        assert not any(RANGE_START_TAG in run.tags for run in runs)
        assert all(run.status == dg.DagsterRunStatus.SUCCESS for run in runs)

    @pytest.mark.integration
    def test_in_memory_value_passes_in_a_range_run_under_the_multiprocess_executor(self, make_range_project, instance):
        built = make_range_project("range-multiprocess", executor=MULTIPROCESS_EXECUTOR)
        options = built.options
        _write_partitions(options.project_path, "data/02_intermediate/sales", THREE_DAYS)

        result = execute_job(built.project, "score_sales", instance, tags=_range_tags(THREE_DAYS[0], THREE_DAYS[-1]))

        assert result.success
        assert len(instance.get_runs()) == 1
        assert _files(options.project_path, "data/07_model_output/scored") == [f"{day}.csv" for day in THREE_DAYS]
        for day in THREE_DAYS:
            scored = pd.read_csv(options.project_path / "data" / "07_model_output" / "scored" / f"{day}.csv")
            assert set(scored["score"]) == {2.0}


@pytest.mark.parametrize("launch", ["job", "asset"])
def test_range_run_with_kedro_mlflow(project_scenario_factory, mlflow_tracking, defs_writer, instance, launch):
    """Task 11.6: one MLflow run covers the range and carries its first and last keys."""
    import mlflow

    options = project_scenario_factory(_scenario_options("range_runs"), project_name=f"range-run-mlflow-{launch}")
    tracking_uri = mlflow_tracking(options)
    _write_partitions(options.project_path, "data/01_raw/sales", TEN_DAYS)
    project = defs_writer(options.project_path, disable_plugins=False)
    tags = _range_tags(TEN_DAYS[0], TEN_DAYS[-1])

    try:
        if launch == "job":
            result = execute_job(project, "load_sales", instance, tags=tags)
        else:
            _, kedro_runs = load_defs(project)
            result = dg.execute_job(
                project.repo.get_reconstructable_job("__ASSET_JOB"),
                instance=instance,
                asset_selection=list(kedro_runs.assets["load_sales_set"].keys),
                tags=tags,
            )
    finally:
        while mlflow.active_run() is not None:
            mlflow.end_run()

    assert result.success
    assert len(instance.get_runs()) == 1
    (run,) = mlflow_runs(tracking_uri)
    assert run.data.tags["partition_range_start"] == TEN_DAYS[0]
    assert run.data.tags["partition_range_end"] == TEN_DAYS[-1]
    assert run.data.tags["dagster_run_id"] == result.run_id
