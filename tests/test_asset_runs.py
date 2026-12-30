# mypy: ignore-errors
"""Tests of the Kedro hooks of asset runs, fired by the executor wrapper of design D13.

The runs go through `dg.execute_job` on the implicit asset job of a reconstructable
definitions file, whose `Definitions` executor is wrapped with `with_kedro_hooks`.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import dagster as dg
import pandas as pd
import pytest
import yaml
from kedro.framework.hooks import hook_impl

from kedro_dagster import KedroRuns, materialize
from kedro_dagster.utils import KEDRO_VERSION, get_asset_key_from_dataset_name

from .scenarios.execution import hook_records, load_defs, mlflow_runs, write_defs
from .scenarios.kedro_projects import PARTITION_SCENARIOS_DIR
from .scenarios.project_factory import KedroProjectOptions

ASSET_JOB = "__ASSET_JOB"

ASSET_RUNS_REGISTRY = """
from kedro.pipeline import Pipeline, node, pipeline


def same(frame):
    return frame


def fail(frame):
    raise ValueError("node failed on purpose")


def split_stats(frame):
    return frame, frame


def add_title(frame, title):
    return frame.assign(title=title)


def register_pipelines():
    ingest = Pipeline([node(same, "raw", "ingested", name="ingest")])
    train = Pipeline([node(same, "ingested", "model", name="train")])
    report = Pipeline([node(same, "model", "report", name="report")])
    regions = pipeline(
        Pipeline([node(same, "raw", "cleaned", name="clean"), node(same, "cleaned", "scored", name="score")]),
        namespace="eu",
        inputs={"raw"},
    )
    broken = Pipeline([node(fail, "raw", "broken_out", name="broken")])
    linked = Pipeline([
        node(split_stats, "raw", ["parted", "parted_stats"], name="split_raw"),
        node(same, "parted_stats", "used", name="use_stats"),
    ])
    titled = Pipeline([node(add_title, ["raw", "params:title"], "titled_out", name="titled")])
    return {
        "__default__": ingest + train + report + regions + linked + titled,
        "ingest": ingest,
        "train": train,
        "regions": regions,
        "broken": broken,
    }
"""

ASSET_RUNS_DATASETS = [
    "raw",
    "ingested",
    "model",
    "report",
    "eu.cleaned",
    "eu.scored",
    "broken_out",
    "parted",
    "used",
    "titled_out",
]

HAND_WRITTEN = """
@dg.asset(name="hand_written")
def hand_written():
    return 1


EXTRA_ASSETS = [hand_written]
"""


def _csv(name):
    return {"type": "pandas.CSVDataset", "filepath": f"data/{name}.csv"}


def _asset_runs_project(
    project_scenario_factory, name, registry=ASSET_RUNS_REGISTRY, datasets=ASSET_RUNS_DATASETS, parameters=None
):
    jobs = {"everything": {"pipeline": {"pipeline_name": "__default__"}}}
    if "broken" in registry:
        jobs["broken"] = {"pipeline": {"pipeline_name": "broken"}}
    options = project_scenario_factory(
        KedroProjectOptions(
            catalog={dataset: _csv(dataset) for dataset in datasets},
            dagster={"jobs": jobs},
            parameters={"title": "Daily"} if parameters is None else parameters,
            pipeline_registry_py=registry,
        ),
        project_name=name,
    )
    data = options.project_path / "data"
    data.mkdir(exist_ok=True)
    for dataset in ("raw", "model"):
        pd.DataFrame({"amount": [1.0, 2.0]}).to_csv(data / f"{dataset}.csv", index=False)
    return options


@pytest.fixture
def asset_project(project_scenario_factory, tmp_path):
    options = _asset_runs_project(project_scenario_factory, "asset-runs")
    project = write_defs(options.project_path, tmp_path, extra_assets=HAND_WRITTEN, record_context_hooks=True)
    load_defs(project)
    return project


def _keys(project, *datasets):
    return [get_asset_key_from_dataset_name(dataset, project.env) for dataset in datasets]


def _materialize(project, instance, *datasets, extra=(), tags=None):
    import dagster as dg

    return dg.execute_job(
        project.repo.get_reconstructable_job(ASSET_JOB),
        instance=instance,
        asset_selection=[*_keys(project, *datasets), *[dg.AssetKey(key) for key in extra]],
        raise_on_error=False,
        tags=tags,
    )


def _pipelines_entry(names):
    """Pipeline name entry of the run params of an asset run, for the installed Kedro."""
    if KEDRO_VERSION >= (1, 2, 0):
        return {"pipeline_names": names}
    return {"pipeline_name": "+".join(names)}


def _pipeline_records(project, hook):
    return [record for record in hook_records(project) if record["hook"] == hook]


class TestAssetRunHooks:
    def test_two_assets_fire_each_pipeline_hook_once(self, asset_project, instance):
        result = _materialize(asset_project, instance, "ingested", "model")

        assert result.success
        names = [record["hook"] for record in hook_records(asset_project)]
        assert names[:3] == ["after_context_created", "after_catalog_created", "before_pipeline_run"]
        assert names[-1] == "after_pipeline_run"
        assert names.count("before_pipeline_run") == 1
        assert names.count("after_pipeline_run") == 1
        (before,) = _pipeline_records(asset_project, "before_pipeline_run")
        assert before["nodes"] == ["ingest", "train"]
        assert before["node_names"] == ["ingest", "train"]
        assert before.items() >= _pipelines_entry(["ingest", "train"]).items()
        assert before["dagster_run_id"] == result.run_id
        assert before["partition_key"] is None

    def test_node_only_in_the_default_pipeline(self, asset_project, instance):
        assert _materialize(asset_project, instance, "report").success

        (before,) = _pipeline_records(asset_project, "before_pipeline_run")
        assert before["node_names"] == ["report"]
        assert before.items() >= _pipelines_entry(["__default__"]).items()

    def test_two_namespaced_nodes_of_one_pipeline(self, asset_project, instance):
        assert _materialize(asset_project, instance, "eu.cleaned", "eu.scored").success

        (before,) = _pipeline_records(asset_project, "before_pipeline_run")
        assert before["node_names"] == ["eu.clean", "eu.score"]
        assert before.items() >= _pipelines_entry(["regions"]).items()

    def test_failing_asset_run_fires_on_pipeline_error_once(self, asset_project, instance):
        result = _materialize(asset_project, instance, "broken_out")

        assert not result.success
        (error,) = _pipeline_records(asset_project, "on_pipeline_error")
        assert "node failed on purpose" in error["error"]
        assert _pipeline_records(asset_project, "after_pipeline_run") == []

    def test_hand_written_asset_alone_fires_no_kedro_hook(self, asset_project, instance):
        result = _materialize(asset_project, instance, extra=["hand_written"])

        assert result.success
        assert hook_records(asset_project) == []

    def test_hand_written_asset_with_a_node_asset(self, asset_project, instance):
        result = _materialize(asset_project, instance, "ingested", extra=["hand_written"])

        assert result.success
        assert {event.step_key for event in result.all_events if event.is_step_success} == {
            "hand_written",
            "ingest_set.ingest",
        }
        (before,) = _pipeline_records(asset_project, "before_pipeline_run")
        assert before["node_names"] == ["ingest"]
        node_hooks = [record for record in hook_records(asset_project) if record["hook"].endswith("_node_run")]
        assert {record["node"] for record in node_hooks} == {"ingest"}


TWO_PROJECT_REGISTRIES = {
    "first": ASSET_RUNS_REGISTRY.replace('name="ingest")', 'name="ingest_first")'),
    "second": ASSET_RUNS_REGISTRY.replace('name="ingest")', 'name="ingest_second")'),
}


def test_two_projects_in_one_process_keep_their_own_jobs(project_scenario_factory, tmp_path, instance):
    """Each run fires the hooks with the pipeline of its own project, though both jobs are named `default`."""
    import dagster as dg

    projects = {}
    for name, registry in TWO_PROJECT_REGISTRIES.items():
        options = project_scenario_factory(
            KedroProjectOptions(
                catalog={dataset: _csv(dataset) for dataset in ASSET_RUNS_DATASETS},
                dagster={"jobs": {"default": {"pipeline": {"pipeline_name": "ingest"}}}},
                pipeline_registry_py=registry,
            ),
            project_name=f"two-projects-{name}",
        )
        (options.project_path / "data").mkdir(exist_ok=True)
        pd.DataFrame({"amount": [1.0]}).to_csv(options.project_path / "data" / "raw.csv", index=False)
        folder = tmp_path / name
        folder.mkdir()
        projects[name] = write_defs(options.project_path, folder, defs_name=f"two_projects_{name}_defs")
        load_defs(projects[name])

    for name, project in projects.items():
        result = dg.execute_job(
            project.repo.get_reconstructable_job("base__default"), instance=instance, raise_on_error=False
        )
        assert result.success
        (before,) = _pipeline_records(project, "before_pipeline_run")
        assert before["nodes"] == [f"ingest_{name}"]


@pytest.fixture
def daily_project(project_scenario_factory, tmp_path):
    path = PARTITION_SCENARIOS_DIR / "per_key_node"
    options = project_scenario_factory(
        KedroProjectOptions(
            catalog=yaml.safe_load((path / "catalog.yml").read_text(encoding="utf-8")),
            dagster=yaml.safe_load((path / "dagster.yml").read_text(encoding="utf-8")),
            pipeline_registry_py=(path / "pipeline_registry.py").read_text(encoding="utf-8"),
        ),
        project_name="asset-runs-daily",
    )
    for key in ("2024-01-01", "2024-01-02", "2024-01-03"):
        folder = options.project_path / "data" / "01_raw" / "sales"
        folder.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({"amount": [1.0, None]}).to_csv(folder / f"{key}.csv", index=False)
    project = write_defs(options.project_path, tmp_path, record_context_hooks=True)
    load_defs(project)
    return project


def test_daily_node_asset_launched_without_a_key_fails_before_any_hook(daily_project, instance):
    result = _materialize(daily_project, instance, "clean_sales")

    assert not result.success
    assert not any(event.is_step_start for event in result.all_events)
    assert hook_records(daily_project) == []
    failure = next(event for event in result.all_events if event.is_run_failure)
    message = failure.event_specific_data.error.to_string()
    assert "'base/clean_sales'" in message
    assert "A partition key is required" in message


def test_daily_node_asset_launched_with_a_key(daily_project, instance):
    result = _materialize(daily_project, instance, "clean_sales", tags={"dagster/partition": "2024-01-02"})

    assert result.success
    (before,) = _pipeline_records(daily_project, "before_pipeline_run")
    assert before["partition_key"] == "2024-01-02"
    assert before["node_names"] == ["clean"]


@pytest.mark.integration
def test_asset_backfill_gives_each_run_its_key(daily_project, backfill):
    keys = ["2024-01-01", "2024-01-02", "2024-01-03"]

    runs = backfill.run(daily_project.defs_file, keys, asset_keys=_keys(daily_project, "clean_sales"))

    assert len(runs) == 3
    before = _pipeline_records(daily_project, "before_pipeline_run")
    assert sorted(record["partition_key"] for record in before) == keys
    assert {record["dagster_run_id"] for record in before} == {run.run_id for run in runs}


def _location(project):
    return sys.modules[project.defs_file.stem].location


def _kedro_materialize(project, *datasets, **kwargs):
    location = _location(project)
    return materialize(
        list(location.named_assets.values()),
        location.kedro_runs,
        resources=location.named_resources | {"io_manager": dg.fs_io_manager},
        selection=_keys(project, *datasets),
        **kwargs,
    )


class _DatasetHooks:
    """Records the dataset hooks of a run, with the node that loads or saves."""

    def __init__(self):
        self.calls = []

    @hook_impl
    def before_dataset_loaded(self, dataset_name, node):
        self.calls.append(("before_dataset_loaded", dataset_name, node.name))

    @hook_impl
    def before_dataset_saved(self, dataset_name, data, node):
        self.calls.append(("before_dataset_saved", dataset_name, node.name))


def _register(project, hooks):
    sys.modules[project.defs_file.stem].translator._context._hook_manager.register(hooks)
    return hooks


def _materializations(result):
    return sorted(
        ((event.asset_key.to_user_string(), event.partition) for event in result.get_asset_materialization_events()),
        key=lambda item: (item[0], item[1] or ""),
    )


class TestMaterialize:
    """Task 9.5, with the node checks of task 9.2 and the events of task 9.3."""

    def test_successful_call_fires_the_hooks_once(self, asset_project, instance):
        result = _kedro_materialize(asset_project, "ingested", "model", instance=instance)

        assert result.success
        (before,) = _pipeline_records(asset_project, "before_pipeline_run")
        assert before["node_names"] == ["ingest", "train"]
        assert before["dagster_run_id"] == result.run_id
        assert len(_pipeline_records(asset_project, "after_pipeline_run")) == 1

    def test_call_without_a_selection_materializes_every_asset(self, asset_project, instance):
        location = _location(asset_project)
        assets = [asset for name, asset in location.named_assets.items() if name != "broken_set"]

        result = materialize(assets, location.kedro_runs, resources=location.named_resources, instance=instance)

        assert result.success
        written = {
            key.to_user_string() for asset in assets if isinstance(asset, dg.AssetsDefinition) for key in asset.keys
        }
        assert {key for key, _ in _materializations(result)} == written
        (before,) = _pipeline_records(asset_project, "before_pipeline_run")
        nodes = {
            node.name
            for name, asset in location.kedro_runs.assets.items()
            if name != "broken_set"
            for node in asset.nodes
        }
        assert set(before["node_names"]) == nodes
        assert len(_pipeline_records(asset_project, "after_pipeline_run")) == 1

    def test_selection_with_no_kedro_asset_fires_no_hook(self, asset_project, instance):
        location = _location(asset_project)
        (hand_written,) = sys.modules[asset_project.defs_file.stem].EXTRA_ASSETS

        result = materialize(
            [*location.named_assets.values(), hand_written],
            location.kedro_runs,
            resources=location.named_resources | {"io_manager": dg.fs_io_manager},
            selection=[hand_written],
            instance=instance,
        )

        assert result.success
        assert _materializations(result) == [("hand_written", None)]
        assert hook_records(asset_project) == []

    def test_kedro_runs_without_the_data_of_the_code_location_is_refused(self, asset_project, instance):
        location = _location(asset_project)

        with pytest.raises(ValueError, match="has no `kedro_run`, `hook_manager` or `catalog`"):
            materialize(
                list(location.named_assets.values()),
                KedroRuns(assets=location.kedro_runs.assets),
                resources=location.named_resources,
                selection=_keys(asset_project, "ingested"),
                instance=instance,
            )

        assert instance.get_runs() == []
        assert hook_records(asset_project) == []

    def test_node_hooks_fire_once_per_node(self, asset_project, instance):
        assert _kedro_materialize(asset_project, "ingested", "model", instance=instance).success

        node_hooks = [(record["hook"], record["node"]) for record in hook_records(asset_project) if "node" in record]
        assert sorted(node_hooks) == [
            ("after_node_run", "ingest"),
            ("after_node_run", "train"),
            ("before_node_run", "ingest"),
            ("before_node_run", "train"),
        ]

    def test_failing_call_raises_after_on_pipeline_error(self, asset_project, instance):
        with pytest.raises(Exception, match="node failed on purpose"):
            _kedro_materialize(asset_project, "broken_out", instance=instance)

        assert len(_pipeline_records(asset_project, "on_pipeline_error")) == 1
        assert [record["node"] for record in hook_records(asset_project) if record["hook"] == "on_node_error"] == [
            "broken"
        ]

    def test_failing_call_without_raising(self, asset_project, instance):
        result = _kedro_materialize(asset_project, "broken_out", instance=instance, raise_on_error=False)

        assert not result.success
        assert len(_pipeline_records(asset_project, "on_pipeline_error")) == 1
        assert _pipeline_records(asset_project, "after_pipeline_run") == []

    def test_subset_of_the_assets(self, asset_project, instance):
        result = _kedro_materialize(asset_project, "ingested", instance=instance)

        assert result.success
        assert _materializations(result) == [("base/ingested", None)]
        (before,) = _pipeline_records(asset_project, "before_pipeline_run")
        assert before["node_names"] == ["ingest"]

    @pytest.mark.parametrize("raise_on_error", [True, False])
    def test_part_of_one_asset_definition_is_refused(self, asset_project, instance, raise_on_error):
        with pytest.raises(ValueError) as excinfo:
            _kedro_materialize(asset_project, "used", instance=instance, raise_on_error=raise_on_error)

        message = str(excinfo.value)
        assert "'split_raw_set'" in message
        assert "'base/used' is selected" in message
        assert "'base/parted' is left out" in message
        assert instance.get_runs() == []
        assert hook_records(asset_project) == []

    def test_whole_asset_definition_runs(self, asset_project, instance):
        result = _kedro_materialize(asset_project, "parted", "used", instance=instance)

        assert result.success
        assert _materializations(result) == [("base/parted", None), ("base/used", None)]

    def test_parameter_in_the_run_config_reaches_the_node(self, asset_project, instance):
        run_config = {"ops": {"titled_set": {"ops": {"titled": {"config": {"params:title": "Weekly"}}}}}}

        result = _kedro_materialize(asset_project, "titled_out", instance=instance, run_config=run_config)

        assert result.success
        titled = pd.read_csv(asset_project.project_path / "data" / "titled_out.csv")
        assert set(titled["title"]) == {"Weekly"}

    def test_dataset_hooks_get_the_node(self, asset_project, instance):
        hooks = _register(asset_project, _DatasetHooks())

        assert _kedro_materialize(asset_project, "ingested", instance=instance).success

        assert hooks.calls == [
            ("before_dataset_loaded", "raw", "ingest"),
            ("before_dataset_saved", "ingested", "ingest"),
        ]

    def test_in_memory_dataset_records_no_materialization(self, asset_project, instance):
        result = _kedro_materialize(asset_project, "parted", "used", instance=instance)

        assert "base/parted_stats" not in {key for key, _ in _materializations(result)}

    def test_plain_dagster_materialize_fails_with_the_node_check(self, asset_project, instance):
        location = _location(asset_project)

        result = dg.materialize(
            list(location.named_assets.values()),
            resources=location.named_resources | {"io_manager": dg.fs_io_manager},
            selection=_keys(asset_project, "ingested"),
            instance=instance,
            raise_on_error=False,
        )

        assert not result.success
        failure = next(event for event in result.all_events if event.is_step_failure)
        assert "kedro_dagster.materialize" in failure.step_failure_data.error.to_string()
        assert hook_records(asset_project) == []


class TestMaterializePartitioned:
    @pytest.mark.parametrize("raise_on_error", [True, False])
    def test_partitioned_asset_without_a_key_is_refused(self, daily_project, instance, raise_on_error):
        with pytest.raises(ValueError, match="A partition key is required"):
            _kedro_materialize(daily_project, "clean_sales", instance=instance, raise_on_error=raise_on_error)

        assert instance.get_runs() == []
        assert hook_records(daily_project) == []

    def test_one_key_records_one_materialization_per_asset(self, daily_project, instance):
        result = _kedro_materialize(daily_project, "clean_sales", instance=instance, partition_key="2024-01-02")

        assert result.success
        assert _materializations(result) == [("base/clean_sales", "2024-01-02")]
        (before,) = _pipeline_records(daily_project, "before_pipeline_run")
        assert before["partition_key"] == "2024-01-02"


@pytest.fixture
def key_param_project(project_scenario_factory, tmp_path):
    path = PARTITION_SCENARIOS_DIR / "producer_of_one_key"
    options = project_scenario_factory(
        KedroProjectOptions(
            catalog=yaml.safe_load((path / "catalog.yml").read_text(encoding="utf-8")),
            dagster=yaml.safe_load((path / "dagster.yml").read_text(encoding="utf-8")),
            parameters=yaml.safe_load((path / "parameters.yml").read_text(encoding="utf-8")),
            pipeline_registry_py=(path / "pipeline_registry.py").read_text(encoding="utf-8"),
        ),
        project_name="asset-runs-key-param",
    )
    project = write_defs(options.project_path, tmp_path)
    load_defs(project)
    return project


def test_node_that_declares_the_key_parameter_receives_the_run_key(key_param_project, instance):
    result = _kedro_materialize(key_param_project, "raw_sales", instance=instance, partition_key="2024-01-03")

    assert result.success
    written = pd.read_csv(key_param_project.project_path / "data" / "01_raw" / "sales" / "2024-01-03.csv")
    assert list(written["day"]) == ["2024-01-03"]


WRITER_REGISTRY = (PARTITION_SCENARIOS_DIR / "writer_of_all_keys" / "pipeline_registry.py").read_text(encoding="utf-8")


@pytest.fixture
def writer_project(project_scenario_factory, tmp_path):
    path = PARTITION_SCENARIOS_DIR / "writer_of_all_keys"
    registry = WRITER_REGISTRY.replace(
        'pipeline = Pipeline([node(split_archive, "archive", "raw_sales", name="split_archive")])',
        'pipeline = Pipeline([node(split_archive, "archive", "raw_sales", name="split_archive")])\n'
        '    cleaning = Pipeline([node(lambda raw_sales: raw_sales, "raw_sales", "cleaned", name="clean")])',
    ).replace('return {"__default__": pipeline}', 'return {"__default__": pipeline, "cleaning": cleaning}')
    catalog = yaml.safe_load((path / "catalog.yml").read_text(encoding="utf-8"))
    catalog["cleaned"] = {**catalog["raw_sales"], "path": "data/02_intermediate/cleaned/"}
    dagster = yaml.safe_load((path / "dagster.yml").read_text(encoding="utf-8"))
    dagster["jobs"]["clean"] = {"pipeline": {"pipeline_name": "cleaning"}}
    options = project_scenario_factory(
        KedroProjectOptions(catalog=catalog, dagster=dagster, pipeline_registry_py=registry),
        project_name="asset-runs-writer",
    )
    archive = options.project_path / catalog["archive"]["filepath"]
    archive.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"key": ["2024-01-01", "2024-01-02"], "amount": [1.0, 2.0]}).to_csv(archive, index=False)
    project = write_defs(options.project_path, tmp_path)
    load_defs(project)
    return project


def test_writer_of_all_keys_runs_once_and_lists_the_written_keys(writer_project, instance):
    result = _kedro_materialize(writer_project, "raw_sales", instance=instance)

    assert result.success
    (before,) = _pipeline_records(writer_project, "before_pipeline_run")
    assert before["partition_key"] is None
    (event,) = result.get_asset_materialization_events()
    assert (event.asset_key.to_user_string(), event.partition) == ("base/raw_sales", None)
    assert event.materialization.metadata["written_keys"] == dg.MetadataValue.json(["2024-01-01", "2024-01-02"])


@pytest.mark.parametrize("raise_on_error", [True, False])
def test_mixed_selection_is_refused(writer_project, instance, raise_on_error):
    with pytest.raises(ValueError) as excinfo:
        _kedro_materialize(
            writer_project,
            "raw_sales",
            "cleaned",
            instance=instance,
            partition_key="2024-01-01",
            raise_on_error=raise_on_error,
        )

    message = str(excinfo.value)
    assert "more than one partition group" in message
    assert "no partition key: 'base/raw_sales'" in message
    assert "'base/cleaned'" in message
    assert "one asset backfill" in message
    assert instance.get_runs() == []
    assert hook_records(writer_project) == []


MODEL_REGISTRY = """
from kedro.pipeline import Pipeline, node
from sklearn.linear_model import LinearRegression


def clean(raw_sales):
    (key, load), = raw_sales.items()
    frame = load().dropna()
    return {key: frame}, LinearRegression().fit(frame[["amount"]], frame["amount"])


def predict(clean_sales, sales_model):
    (key, load), = clean_sales.items()
    frame = load()
    return {key: frame.assign(prediction=sales_model.predict(frame[["amount"]]))}


def register_pipelines():
    return {
        "__default__": Pipeline([
            node(clean, "raw_sales", ["clean_sales", "sales_model"], name="clean"),
            node(predict, ["clean_sales", "sales_model"], "predictions", name="predict"),
        ])
    }
"""


def test_tracked_model_between_two_keyed_nodes_records_no_materialization(
    project_scenario_factory, mlflow_tracking, tmp_path, instance
):
    """Task 9.3: a model that one per-key node logs and another reads is not an asset."""
    import mlflow

    pytest.importorskip("sklearn")
    path = PARTITION_SCENARIOS_DIR / "per_key_node"
    catalog = yaml.safe_load((path / "catalog.yml").read_text(encoding="utf-8"))
    catalog["sales_model"] = {"type": "kedro_mlflow.io.models.MlflowModelTrackingDataset", "flavor": "mlflow.sklearn"}
    catalog["predictions"] = {**catalog["clean_sales"], "path": "data/07_model_output/predictions/"}
    options = project_scenario_factory(
        KedroProjectOptions(
            catalog=catalog,
            dagster=yaml.safe_load((path / "dagster.yml").read_text(encoding="utf-8")),
            pipeline_registry_py=MODEL_REGISTRY,
        ),
        project_name="asset-runs-tracked-model",
    )
    mlflow_tracking(options)
    folder = options.project_path / "data" / "01_raw" / "sales"
    folder.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"amount": [1.0, 2.0, None]}).to_csv(folder / "2024-01-02.csv", index=False)
    project = write_defs(options.project_path, tmp_path, disable_plugins=False)
    load_defs(project)

    try:
        result = _kedro_materialize(
            project, "clean_sales", "predictions", instance=instance, partition_key="2024-01-02"
        )
    finally:
        while mlflow.active_run() is not None:
            mlflow.end_run()

    assert result.success
    assert _materializations(result) == [("base/clean_sales", "2024-01-02"), ("base/predictions", "2024-01-02")]


MLFLOW_ASSETS_REGISTRY = """
from kedro.pipeline import Pipeline, node


def ingest(raw, model):
    return raw


def train(ingested):
    return ingested


def fail(raw):
    raise ValueError("node failed on purpose")


def register_pipelines():
    good = Pipeline([
        node(ingest, ["raw", "params:model"], "ingested", name="ingest"),
        node(train, "ingested", "trained", name="train"),
    ])
    broken = Pipeline([node(fail, "raw", "broken_out", name="broken")])
    return {"__default__": good, "broken": broken}
"""

MULTIPROCESS_EXECUTOR = "with_kedro_hooks(dg.multiprocess_executor, location.kedro_runs)"


def _mlflow_assets_project(project_scenario_factory, mlflow_tracking, tmp_path, name, executor=None):
    """A project with kedro-mlflow, which logs its dictionary parameters flattened."""
    options = _asset_runs_project(
        project_scenario_factory,
        name,
        registry=MLFLOW_ASSETS_REGISTRY,
        datasets=["raw", "ingested", "trained", "broken_out"],
        parameters={"model": {"alpha": 0.5, "fit": {"tol": 0.1}}},
    )
    tracking_uri = mlflow_tracking(options)
    mlflow_file = options.project_path / "conf" / options.env / "mlflow.yml"
    mlflow_config = yaml.safe_load(mlflow_file.read_text(encoding="utf-8"))
    mlflow_config["tracking"]["params"] = {"dict_params": {"flatten": True}}
    mlflow_file.write_text(yaml.safe_dump(mlflow_config), encoding="utf-8")
    kwargs = {} if executor is None else {"executor": executor}
    project = write_defs(options.project_path, tmp_path, disable_plugins=False, **kwargs)
    project.tracking_uri = tracking_uri
    load_defs(project)
    return project


def _end_mlflow_runs():
    """Do not leave an MLflow run active for the next test."""
    import mlflow

    while mlflow.active_run() is not None:
        mlflow.end_run()


def test_asset_runs_with_kedro_mlflow(project_scenario_factory, mlflow_tracking, tmp_path, instance):
    """Task 9.7: kedro-mlflow tracks each asset run of the wrapped in-process executor in its own MLflow run."""
    project = _mlflow_assets_project(project_scenario_factory, mlflow_tracking, tmp_path, "asset-runs-mlflow")

    try:
        succeeded = _materialize(project, instance, "ingested", "trained")
        failed = _materialize(project, instance, "broken_out")
    finally:
        _end_mlflow_runs()

    assert succeeded.success
    assert not failed.success
    runs = {run.data.tags["dagster_run_id"]: run for run in mlflow_runs(project.tracking_uri)}
    assert set(runs) == {succeeded.run_id, failed.run_id}
    assert runs[succeeded.run_id].info.status == "FINISHED"
    assert runs[failed.run_id].info.status == "FAILED"
    assert runs[succeeded.run_id].data.params == {"model.alpha": "0.5", "model.fit.tol": "0.1"}
    events = succeeded.get_asset_materialization_events()
    assert sorted(event.asset_key.to_user_string() for event in events) == ["base/ingested", "base/trained"]
    run_id = runs[succeeded.run_id].info.run_id
    for event in events:
        assert run_id in event.materialization.metadata["mlflow_run_url"].url


@pytest.mark.integration
def test_failed_asset_run_under_the_multiprocess_executor_with_mlflow(
    project_scenario_factory, mlflow_tracking, tmp_path, instance
):
    """Task 9.7: a failed asset run in step processes, with the dagster-mlflow resource, ends its MLflow run FAILED."""
    project = _mlflow_assets_project(
        project_scenario_factory,
        mlflow_tracking,
        tmp_path,
        "asset-runs-mlflow-multiprocess",
        executor=MULTIPROCESS_EXECUTOR,
    )
    assert "mlflow" in _location(project).named_resources

    try:
        result = _materialize(project, instance, "broken_out")
    finally:
        _end_mlflow_runs()

    assert not result.success
    (run,) = mlflow_runs(project.tracking_uri)
    assert run.data.tags["dagster_run_id"] == result.run_id
    assert run.info.status == "FAILED"


# Task 9.12: a selection of assets of more than one partition group.


def _run_failure_message(result):
    failure = next(event for event in result.all_events if event.is_run_failure)
    return failure.event_specific_data.error.to_string()


def _assert_refused_before_any_node(project, result):
    assert not result.success
    assert not any(event.is_step_start for event in result.all_events)
    assert hook_records(project) == []


def _sales_options(project_scenario_factory, name, registry, catalog, jobs, files=()):
    """A project with daily sales files under `data/01_raw/sales` for each key of `files`."""
    options = project_scenario_factory(
        KedroProjectOptions(catalog=catalog, dagster={"jobs": jobs}, pipeline_registry_py=registry),
        project_name=name,
    )
    folder = options.project_path / "data" / "01_raw" / "sales"
    folder.mkdir(parents=True, exist_ok=True)
    for key in files:
        pd.DataFrame({"amount": [1.0, None]}).to_csv(folder / f"{key}.csv", index=False)
    return options


def _partitioned(path, partition):
    return {
        "type": "kedro_dagster.DagsterPartitionedDataset",
        "path": path,
        "filename_suffix": ".csv",
        "dataset": {"type": "pandas.CSVDataset"},
        "partition": partition,
    }


DAILY = {"type": "dagster.DailyPartitionsDefinition", "start_date": "2024-01-01"}
WEEKLY = {"type": "dagster.WeeklyPartitionsDefinition", "start_date": "2024-01-07"}

MIXED_REGISTRY = """
import pandas as pd
from kedro.pipeline import Pipeline, node


def split_archive(archive):
    return {key: frame.drop(columns="key") for key, frame in archive.groupby("key")}


def clean(raw_sales):
    return {key: load().dropna() for key, load in raw_sales.items()}


def summarize(clean_sales):
    return pd.DataFrame({"key": list(clean_sales), "total": [load()["amount"].sum() for load in clean_sales.values()]})


def register_pipelines():
    split = Pipeline([node(split_archive, "archive", "raw_sales", name="split_archive")])
    cleaning = Pipeline([node(clean, "raw_sales", "clean_sales", name="clean")])
    summary = Pipeline([node(summarize, "clean_sales", "sales_summary", name="summarize")])
    return {"__default__": split + cleaning + summary, "split": split, "cleaning": cleaning, "summary": summary}
"""

MIXED_KEYS = ["2024-01-01", "2024-01-02", "2024-01-03"]


@pytest.fixture
def mixed_project(project_scenario_factory, tmp_path):
    """A writer of all keys, a per-key node that reads it and a collector of the per-key output."""
    options = _sales_options(
        project_scenario_factory,
        "asset-runs-mixed",
        MIXED_REGISTRY,
        {
            "archive": {"type": "pandas.CSVDataset", "filepath": "data/01_raw/archive.csv"},
            "raw_sales": _partitioned("data/01_raw/sales/", DAILY),
            "clean_sales": _partitioned("data/02_intermediate/sales/", DAILY),
            "sales_summary": {"type": "pandas.CSVDataset", "filepath": "data/08_reporting/sales_summary.csv"},
        },
        {
            "split_archive": {"pipeline": {"pipeline_name": "split"}},
            "clean_sales": {"pipeline": {"pipeline_name": "cleaning"}},
            "summarize_sales": {"pipeline": {"pipeline_name": "summary"}},
        },
    )
    archive = pd.DataFrame({"key": MIXED_KEYS, "amount": [1.0, 2.0, 3.0]})
    archive.to_csv(options.project_path / "data" / "01_raw" / "archive.csv", index=False)
    project = write_defs(options.project_path, tmp_path)
    load_defs(project)
    return project


MIXED_DATASETS = ("raw_sales", "clean_sales", "sales_summary")


def test_mixed_selection_fails_in_the_wrapped_executor(mixed_project, instance):
    result = _materialize(mixed_project, instance, *MIXED_DATASETS, tags={"dagster/partition": "2024-01-01"})

    _assert_refused_before_any_node(mixed_project, result)
    message = _run_failure_message(result)
    assert "more than one partition group" in message
    assert "no partition key: 'base/raw_sales', 'base/sales_summary'" in message
    assert "'base/clean_sales'" in message
    assert "Launch the selection as one asset backfill" in message

    with pytest.raises(ValueError) as excinfo:
        _kedro_materialize(mixed_project, *MIXED_DATASETS, instance=instance, partition_key="2024-01-01")
    assert str(excinfo.value) in message
    assert len(instance.get_runs()) == 1


@pytest.mark.integration
def test_asset_backfill_of_a_mixed_selection_runs_each_group(mixed_project, backfill):
    runs = backfill.run(mixed_project.defs_file, MIXED_KEYS, asset_keys=_keys(mixed_project, *MIXED_DATASETS))

    assert all(run.status == dg.DagsterRunStatus.SUCCESS for run in runs)
    by_selection = {}
    for run in runs:
        selection = tuple(sorted(key.to_user_string() for key in run.asset_selection))
        by_selection.setdefault(selection, []).append(run.tags.get("dagster/partition"))
    assert {selection: sorted(keys, key=str) for selection, keys in by_selection.items()} == {
        ("base/raw_sales",): [None],
        ("base/clean_sales",): MIXED_KEYS,
        ("base/sales_summary",): [None],
    }


@pytest.fixture
def daily_weekly_project(project_scenario_factory, tmp_path):
    path = PARTITION_SCENARIOS_DIR / "daily_and_weekly_jobs"
    options = _sales_options(
        project_scenario_factory,
        "asset-runs-daily-weekly",
        (path / "pipeline_registry.py").read_text(encoding="utf-8"),
        yaml.safe_load((path / "catalog.yml").read_text(encoding="utf-8")),
        yaml.safe_load((path / "dagster.yml").read_text(encoding="utf-8"))["jobs"],
        files=[f"2024-01-{day:02d}" for day in range(7, 14)],
    )
    project = write_defs(options.project_path, tmp_path)
    load_defs(project)
    return project


def test_daily_and_weekly_assets_in_one_run_fail(daily_weekly_project, instance):
    result = _materialize(
        daily_weekly_project, instance, "clean_sales", "weekly_sales", tags={"dagster/partition": "2024-01-07"}
    )

    _assert_refused_before_any_node(daily_weekly_project, result)
    message = _run_failure_message(result)
    assert "'base/clean_sales'" in message
    assert "'base/weekly_sales'" in message
    assert "Launch the selection as one asset backfill" in message

    with pytest.raises(ValueError) as excinfo:
        _kedro_materialize(
            daily_weekly_project, "clean_sales", "weekly_sales", instance=instance, partition_key="2024-01-07"
        )
    assert str(excinfo.value) in message


@pytest.mark.integration
def test_asset_backfill_of_a_week_runs_seven_days_then_the_week(daily_weekly_project, backfill):
    week = [f"2024-01-{day:02d}" for day in range(7, 14)]

    runs = backfill.run(
        daily_weekly_project.defs_file, week, asset_keys=_keys(daily_weekly_project, "clean_sales", "weekly_sales")
    )

    assert all(run.status == dg.DagsterRunStatus.SUCCESS for run in runs)
    records = {record.dagster_run.run_id: record for record in backfill.instance.get_run_records()}
    daily = [run for run in runs if run.asset_selection == set(_keys(daily_weekly_project, "clean_sales"))]
    (weekly,) = [run for run in runs if run.asset_selection == set(_keys(daily_weekly_project, "weekly_sales"))]
    assert len(runs) == 8
    assert sorted(run.tags["dagster/partition"] for run in daily) == week
    assert weekly.tags["dagster/partition"] == "2024-01-07"
    assert records[weekly.run_id].start_time >= max(records[run.run_id].end_time for run in daily)


INDEPENDENT_REGISTRY = """
from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    return {key: load().dropna() for key, load in raw_sales.items()}


def copy_week(raw_weeks):
    return {key: load() for key, load in raw_weeks.items()}


def register_pipelines():
    daily = Pipeline([node(clean, "raw_sales", "clean_sales", name="clean")])
    weekly = Pipeline([node(copy_week, "raw_weeks", "weekly_copy", name="copy_week")])
    return {"__default__": daily + weekly, "daily": daily, "weekly": weekly}
"""


def test_independent_daily_and_weekly_assets_need_one_backfill_each(project_scenario_factory, tmp_path, instance):
    options = _sales_options(
        project_scenario_factory,
        "asset-runs-independent-groups",
        INDEPENDENT_REGISTRY,
        {
            "raw_sales": _partitioned("data/01_raw/sales/", DAILY),
            "clean_sales": _partitioned("data/02_intermediate/sales/", DAILY),
            "raw_weeks": _partitioned("data/01_raw/weeks/", WEEKLY),
            "weekly_copy": _partitioned("data/02_intermediate/weeks/", WEEKLY),
        },
        {"daily": {"pipeline": {"pipeline_name": "daily"}}, "weekly": {"pipeline": {"pipeline_name": "weekly"}}},
    )
    project = write_defs(options.project_path, tmp_path)
    load_defs(project)

    result = _materialize(project, instance, "clean_sales", "weekly_copy", tags={"dagster/partition": "2024-01-07"})

    _assert_refused_before_any_node(project, result)
    message = _run_failure_message(result)
    assert "'base/clean_sales'" in message
    assert "'base/weekly_copy'" in message
    assert "Launch one asset backfill per group." in message


DAILY_HAND_WRITTEN = """
@dg.asset(name="daily_hand_written", partitions_def=dg.DailyPartitionsDefinition(start_date="2024-01-01"))
def daily_hand_written():
    return 1


EXTRA_ASSETS = [daily_hand_written]
"""


def test_daily_hand_written_asset_with_a_no_key_node_asset(project_scenario_factory, tmp_path, instance):
    """Scenario "daily hand-written asset with a no-key node asset"."""
    from kedro_dagster.utils import describe_partitions_definition

    options = _asset_runs_project(project_scenario_factory, "asset-runs-daily-hand-written")
    project = write_defs(options.project_path, tmp_path, extra_assets=DAILY_HAND_WRITTEN)
    load_defs(project)

    result = _materialize(
        project, instance, "ingested", extra=["daily_hand_written"], tags={"dagster/partition": "2024-01-02"}
    )

    _assert_refused_before_any_node(project, result)
    message = _run_failure_message(result)
    daily = describe_partitions_definition(dg.DailyPartitionsDefinition(start_date="2024-01-01"))
    assert f"{daily}: 'daily_hand_written'" in message
    assert "no partition key: 'base/ingested'" in message
    assert "Launch one asset backfill per group." in message


class TestLinkedSetLaunchPaths:
    """Task 9.13: what kedro-dagster builds for a set of two nodes linked by an in-memory dataset."""

    def _defs(self, project):
        return sys.modules[project.defs_file.stem].defs

    def test_asset_definition_of_the_set_is_not_subsettable(self, asset_project):
        assert _location(asset_project).named_assets["split_raw_set"].can_subset is False

    def test_one_output_selects_every_asset_of_the_set(self, asset_project):
        selection = dg.AssetSelection.assets(*_keys(asset_project, "used")).required_multi_asset_neighbors()
        resolved = selection.resolve(self._defs(asset_project).resolve_asset_graph())
        assert resolved == set(_keys(asset_project, "parted", "used"))

    def test_subset_of_the_implicit_asset_job_with_one_output_is_refused(self, asset_project):
        defs = self._defs(asset_project)
        # Dagster 1.11 added `resolve_implicit_global_asset_job_def`.
        resolve = getattr(defs, "resolve_implicit_global_asset_job_def", None) or defs.get_implicit_global_asset_job_def
        with pytest.raises(dg.DagsterInvalidSubsetError):
            resolve().get_subset(asset_selection=set(_keys(asset_project, "used")))


RETRY_REGISTRY = """
import uuid
from pathlib import Path

from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    (key, load), = raw_sales.items()
    return {key: load().dropna()}, {"token": uuid.uuid4().hex}


def score(clean_sales, stats, fail_flag):
    if Path(fail_flag).exists():
        raise ValueError("score failed on purpose")
    (key, load), = clean_sales.items()
    return {key: load().assign(token=stats["token"])}


def register_pipelines():
    return {
        "__default__": Pipeline([
            node(clean, "raw_sales", ["clean_sales", "stats"], name="clean"),
            node(score, ["clean_sales", "stats", "params:fail_flag"], "scored", name="score"),
        ])
    }
"""


@pytest.mark.integration
def test_reexecution_of_a_failed_set_reruns_only_the_failed_node(project_scenario_factory, tmp_path, instance):
    """Task 9.13: under the multiprocess executor, a re-execution from the failure of the second node
    of a set reruns that node only, which receives the in-memory value stored by the first run.
    """
    fail_flag = tmp_path / "fail"
    fail_flag.touch()
    options = project_scenario_factory(
        KedroProjectOptions(
            catalog={
                "raw_sales": _partitioned("data/01_raw/sales/", DAILY),
                "clean_sales": _partitioned("data/02_intermediate/sales/", DAILY),
                "scored": _partitioned("data/07_model_output/sales/", DAILY),
            },
            dagster={"jobs": {"score": {"pipeline": {"pipeline_name": "__default__"}}}},
            parameters={"fail_flag": str(fail_flag)},
            pipeline_registry_py=RETRY_REGISTRY,
        ),
        project_name="asset-runs-reexecution",
    )
    folder = options.project_path / "data" / "01_raw" / "sales"
    folder.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"amount": [1.0, None]}).to_csv(folder / "2024-01-02.csv", index=False)
    project = write_defs(options.project_path, tmp_path, executor=MULTIPROCESS_EXECUTOR)
    load_defs(project)
    tags = {"dagster/partition": "2024-01-02"}

    failed = _materialize(project, instance, "clean_sales", "scored", tags=tags)
    fail_flag.unlink()
    rerun = dg.execute_job(
        project.repo.get_reconstructable_job(ASSET_JOB),
        instance=instance,
        reexecution_options=dg.ReexecutionOptions.from_failure(failed.run_id, instance),
        tags=tags,
        raise_on_error=False,
    )

    assert not failed.success
    assert rerun.success
    assert [event.step_key for event in rerun.all_events if event.is_step_start] == ["clean_set.score"]
    node_runs = [record["node"] for record in _pipeline_records(project, "before_node_run")]
    assert sorted(node_runs) == ["clean", "score", "score"]
    scored = pd.read_csv(options.project_path / "data" / "07_model_output" / "sales" / "2024-01-02.csv")
    (token,) = set(scored["token"])
    assert len(token) == 32


TRACKING_REGISTRY = """
import pickle
from pathlib import Path

import pandas as pd
from kedro.io import AbstractDataset
from kedro.pipeline import Pipeline, node


class MlflowModelTrackingDataset(AbstractDataset):
    \"\"\"Test double with the class name of the kedro-mlflow dataset, stored in a file.\"\"\"

    def __init__(self, filepath):
        self._filepath = Path(filepath)

    def _save(self, data):
        self._filepath.parent.mkdir(parents=True, exist_ok=True)
        self._filepath.write_bytes(pickle.dumps(data))

    def _load(self):
        return pickle.loads(self._filepath.read_bytes())

    def _describe(self):
        return {"filepath": str(self._filepath)}


def train(raw_sales):
    return {"mean": float(raw_sales["amount"].mean())}


def evaluate(model, fail_flag):
    if Path(fail_flag).exists():
        raise ValueError("evaluate failed on purpose")
    return pd.DataFrame({"mean": [model["mean"]]})


def register_pipelines():
    return {
        "__default__": Pipeline([
            node(train, "raw_sales", "model", name="train"),
            node(evaluate, ["model", "params:fail_flag"], "report", name="evaluate"),
        ])
    }
"""


@pytest.fixture
def tracking_project(project_scenario_factory, tmp_path):
    """`train` writes `model`, a stand-in for a kedro-mlflow `MlflowModelTrackingDataset`, and `evaluate`
    reads it and fails while the file `fail_flag` exists. Steps run in separate processes.
    """
    fail_flag = tmp_path / "fail"
    fail_flag.touch()
    project_name = "asset-runs-tracking-reexecution"
    package = project_name.replace("-", "_")
    options = project_scenario_factory(
        KedroProjectOptions(
            catalog={
                "raw_sales": {"type": "pandas.CSVDataset", "filepath": "data/01_raw/sales.csv"},
                "model": {
                    "type": f"{package}.pipeline_registry.MlflowModelTrackingDataset",
                    "filepath": str(tmp_path / "model.pkl"),
                },
                "report": {"type": "pandas.CSVDataset", "filepath": "data/08_reporting/report.csv"},
            },
            dagster={"jobs": {"train_and_evaluate": {"pipeline": {"pipeline_name": "__default__"}}}},
            parameters={"fail_flag": str(fail_flag)},
            pipeline_registry_py=TRACKING_REGISTRY,
        ),
        project_name=project_name,
    )
    folder = options.project_path / "data" / "01_raw"
    folder.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"amount": [1.0, 3.0]}).to_csv(folder / "sales.csv", index=False)
    project = write_defs(options.project_path, tmp_path, executor=MULTIPROCESS_EXECUTOR)
    load_defs(project)
    return SimpleNamespace(project=project, fail_flag=fail_flag)


def _first_failure(tracking_project, instance, launch):
    project = tracking_project.project
    if launch == "job":
        job = project.repo.get_reconstructable_job(f"{project.env}__train_and_evaluate")
        failed = dg.execute_job(job, instance=instance, raise_on_error=False)
    else:
        job = project.repo.get_reconstructable_job(ASSET_JOB)
        failed = _materialize(project, instance, "report")
    assert not failed.success
    tracking_project.fail_flag.unlink()
    return job, failed


@pytest.mark.integration
class TestReexecutionOfATrackingSet:
    """Task 7.6: a re-execution that runs part of a set linked by a kedro-mlflow tracking dataset is rejected."""

    @pytest.mark.parametrize("launch", ["job", "asset"])
    def test_reexecution_from_the_failure_of_the_reading_node_fails(self, tracking_project, instance, launch):
        job, failed = _first_failure(tracking_project, instance, launch)
        hooks_before = hook_records(tracking_project.project)

        rerun = dg.execute_job(
            job,
            instance=instance,
            reexecution_options=dg.ReexecutionOptions.from_failure(failed.run_id, instance),
            raise_on_error=False,
        )

        assert not rerun.success
        failure = next(event for event in rerun.all_events if event.is_run_failure)
        message = failure.event_specific_data.error.to_string()
        for text in ("runs 'evaluate' but not 'train'", "'evaluate', 'train'", "kedro-mlflow", "whole run"):
            assert text in message
        assert not any(event.is_step_start for event in rerun.all_events)
        assert hook_records(tracking_project.project) == hooks_before

    @pytest.mark.parametrize("launch", ["job", "asset"])
    def test_reexecution_of_every_step_runs(self, tracking_project, instance, launch):
        job, failed = _first_failure(tracking_project, instance, launch)

        rerun = dg.execute_job(
            job,
            instance=instance,
            reexecution_options=dg.ReexecutionOptions(parent_run_id=failed.run_id),
            raise_on_error=False,
        )

        assert rerun.success
        started = sorted(event.step_key.rsplit(".", 1)[-1] for event in rerun.all_events if event.is_step_start)
        assert started == ["evaluate", "train"]


LEFT_OUT_READER_REGISTRY = (
    TRACKING_REGISTRY
    .replace(
        """def train(raw_sales):
    return {"mean": float(raw_sales["amount"].mean())}""",
        """def train(raw_sales):
    model = {"mean": float(raw_sales["amount"].mean())}
    return model, pd.DataFrame({"mean": [model["mean"]]})""",
    )
    .replace(
        """def evaluate(model, fail_flag):
    if Path(fail_flag).exists():
        raise ValueError("evaluate failed on purpose")
    return pd.DataFrame({"mean": [model["mean"]]})""",
        """def evaluate(model):
    return None""",
    )
    .replace(
        'node(train, "raw_sales", "model", name="train")',
        'node(train, "raw_sales", ["model", "report"], name="train")',
    )
    .replace(
        'node(evaluate, ["model", "params:fail_flag"], "report", name="evaluate")',
        'node(evaluate, "model", None, name="evaluate")',
    )
)


@pytest.mark.integration
class TestAssetWithAReaderLeftOutOfItsGraph:
    """`train` writes `report` and `model`, and `evaluate` reads `model` and writes nothing, so the
    asset graph of the set leaves `evaluate` out and no node of the graph reads `model`.
    """

    @pytest.fixture(params=["memory", "tracking"])
    def left_out_project(self, request, project_scenario_factory, tmp_path):
        project_name = f"asset-runs-left-out-{request.param}"
        package = project_name.replace("-", "_")
        catalog = {
            "raw_sales": {"type": "pandas.CSVDataset", "filepath": "data/01_raw/sales.csv"},
            "report": {"type": "pandas.CSVDataset", "filepath": "data/08_reporting/report.csv"},
        }
        if request.param == "tracking":
            catalog["model"] = {
                "type": f"{package}.pipeline_registry.MlflowModelTrackingDataset",
                "filepath": str(tmp_path / "model.pkl"),
            }
        options = project_scenario_factory(
            KedroProjectOptions(
                catalog=catalog,
                dagster={"jobs": {"train_and_evaluate": {"pipeline": {"pipeline_name": "__default__"}}}},
                pipeline_registry_py=LEFT_OUT_READER_REGISTRY,
            ),
            project_name=project_name,
        )
        folder = options.project_path / "data" / "01_raw"
        folder.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({"amount": [1.0, 3.0]}).to_csv(folder / "sales.csv", index=False)
        return write_defs(options.project_path, tmp_path, executor=MULTIPROCESS_EXECUTOR)

    def test_asset_run_writes_the_asset(self, left_out_project, instance):
        _, kedro_runs = load_defs(left_out_project)
        assert [node.name for node in kedro_runs.assets["train_set"].nodes] == ["train"]

        result = _materialize(left_out_project, instance, "report")

        assert result.success
        report = left_out_project.project_path / "data" / "08_reporting" / "report.csv"
        assert pd.read_csv(report)["mean"].tolist() == [2.0]

    def test_reexecution_of_every_step_runs(self, left_out_project, instance):
        first = _materialize(left_out_project, instance, "report")
        assert first.success

        rerun = dg.execute_job(
            left_out_project.repo.get_reconstructable_job(ASSET_JOB),
            instance=instance,
            reexecution_options=dg.ReexecutionOptions(parent_run_id=first.run_id),
            raise_on_error=False,
        )

        assert rerun.success
        started = [event.step_key for event in rerun.all_events if event.is_step_start]
        assert started == ["train_set.train"]

    def test_job_run_runs_the_left_out_reader(self, left_out_project, instance):
        job = left_out_project.repo.get_reconstructable_job(f"{left_out_project.env}__train_and_evaluate")

        result = dg.execute_job(job, instance=instance, raise_on_error=False)

        assert result.success
        started = sorted(event.step_key for event in result.all_events if event.is_step_start)
        assert started == ["evaluate", "train"]
