# mypy: ignore-errors
"""Tests of the graph-backed assets that `NodeTranslator` builds, one per linked set of nodes.

The lineage project holds the unpartitioned cases: sets linked by in-memory datasets,
sets merged because their assets depend on each other, `written_by` metadata and dataset
metadata. The partitioned cases load the scenario folders of `tests/scenarios/partitions/`.
"""

from __future__ import annotations

import dagster as dg
import kedro.framework.session.session as kedro_session
import pandas as pd
import pytest
import yaml
from kedro.framework.session import KedroSession
from kedro.framework.startup import bootstrap_project

from kedro_dagster import materialize
from kedro_dagster.translator import KedroProjectTranslator

from .scenarios.kedro_projects import PARTITION_SCENARIOS_DIR as PARTITION_SCENARIOS
from .scenarios.project_factory import KedroProjectOptions

LINEAGE_REGISTRY = """
import pandas as pd
from kedro.pipeline import Pipeline, node


def split(frame):
    return frame, frame


def merge(left, right):
    return pd.concat([left, right])


def same(frame):
    return frame


def audit(frame):
    return None


def register_pipelines():
    clean = Pipeline([
        node(split, "raw_a", ["cleaned", "stats"], name="clean"),
        node(merge, ["stats", "raw_b"], "stats_report", name="log_stats"),
        node(audit, "stats", None, name="audit"),
    ])
    model = Pipeline([
        node(split, "cleaned", ["model", "train_stats"], name="train"),
        node(same, "model", "predictions", name="predict"),
        node(merge, ["train_stats", "predictions"], "summary", name="report"),
        node(same, "summary", "totals", name="total"),
        node(same, "raw_b", "scratch", name="scratch"),
    ])
    parts = Pipeline([
        node(same, "raw_b", "parts", name="split_parts"),
        node(same, "parts", "parts_clean", name="clean_parts"),
    ])
    extra = Pipeline([node(same, "cleaned", "fitted", name="fit")])
    return {"__default__": clean + model, "clean": clean, "model": model, "parts": parts, "extra": extra}
"""

LINEAGE_DATASETS = [
    "raw_a",
    "raw_b",
    "cleaned",
    "stats_report",
    "model",
    "predictions",
    "summary",
    "parts",
    "parts_clean",
    "fitted",
]

LINEAGE_JOBS = {
    "etl_full": {"pipeline": {"pipeline_name": "__default__"}},
    "etl_clean": {"pipeline": {"pipeline_name": "clean"}},
    "predict_only": {"pipeline": {"pipeline_name": "model", "node_names": ["predict"]}},
    "parts_job": {"pipeline": {"pipeline_name": "parts", "node_names": ["clean_parts"]}},
}


def _load(options, translate_all=False):
    """Translate a project. The hooks of installed Kedro plugins are left out, as in `write_defs`."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(kedro_session, "_register_hooks_entry_points", lambda *args, **kwargs: None)
        bootstrap_project(options.project_path)
        session = KedroSession.create(project_path=options.project_path, env=options.env)
        session.load_context()
        return KedroProjectTranslator(project_path=options.project_path, env=options.env).to_dagster(
            translate_all=translate_all
        )


def _csv(name):
    return {"type": "pandas.CSVDataset", "filepath": f"data/{name}.csv"}


@pytest.fixture(scope="module")
def lineage_project(project_scenario_factory):
    catalog = {name: _csv(name) for name in LINEAGE_DATASETS}
    catalog["totals"] = {
        **_csv("totals"),
        "metadata": {"group_name": "reporting", "description": "Weekly totals", "owner": "finance"},
    }
    options = project_scenario_factory(
        KedroProjectOptions(catalog=catalog, dagster={"jobs": LINEAGE_JOBS}, pipeline_registry_py=LINEAGE_REGISTRY),
        project_name="node-assets-lineage",
    )
    data = options.project_path / "data"
    data.mkdir(exist_ok=True)
    for name in ("raw_a", "raw_b"):
        pd.DataFrame({"amount": [1.0, 2.0]}).to_csv(data / f"{name}.csv", index=False)
    return options


@pytest.fixture(scope="module")
def lineage(lineage_project):
    return _load(lineage_project)


def _key(options, name):
    return dg.AssetKey([options.env, name])


def _specs(asset):
    return [asset] if isinstance(asset, dg.AssetSpec) else list(asset.specs)


def _ops(asset):
    return sorted(op.name for op in asset.node_def.node_defs)


class TestLinkedSets:
    def test_written_datasets_are_materializable_and_a_pipeline_input_is_not(self, lineage, lineage_project):
        clean_set = lineage.named_assets["clean_set"]
        assert isinstance(clean_set, dg.AssetsDefinition)
        assert set(clean_set.keys) == {_key(lineage_project, "cleaned"), _key(lineage_project, "stats_report")}
        assert isinstance(lineage.named_assets["raw_a"], dg.AssetSpec)
        assert lineage.named_assets["raw_a"].group_name == "external"

    def test_in_memory_dataset_is_not_an_asset(self, lineage, lineage_project):
        keys = {spec.key for asset in lineage.named_assets.values() for spec in _specs(asset)}
        assert _key(lineage_project, "stats") not in keys
        assert _key(lineage_project, "train_stats") not in keys

    def test_nodes_linked_by_an_in_memory_dataset_give_one_asset_with_two_ops(self, lineage):
        clean_set = lineage.named_assets["clean_set"]
        assert _ops(clean_set) == ["clean", "log_stats"]
        assert clean_set.can_subset is False

    def test_node_with_no_outputs_is_left_out_of_the_asset_and_runs_in_its_job(self, lineage):
        assert "audit" not in _ops(lineage.named_assets["clean_set"])
        job_ops = {node.name for node in lineage.named_jobs["etl_clean"].graph.node_defs}
        assert {"clean", "log_stats", "audit"} <= job_ops

    def test_set_with_no_persisted_output_has_no_asset(self, lineage):
        assert "scratch_set" not in lineage.named_assets
        assert "scratch" in {node.name for node in lineage.named_jobs["etl_full"].graph.node_defs}

    def test_each_output_has_the_parents_of_its_own_node(self, lineage, lineage_project):
        deps = lineage.named_assets["clean_set"].asset_deps
        assert deps[_key(lineage_project, "cleaned")] == {_key(lineage_project, "raw_a")}
        # `log_stats` reads `raw_a` through the in-memory dataset `stats`.
        assert deps[_key(lineage_project, "stats_report")] == {
            _key(lineage_project, "raw_a"),
            _key(lineage_project, "raw_b"),
        }

    def test_node_linked_to_no_other_node_gives_a_set_of_one(self, lineage, lineage_project):
        total_set = lineage.named_assets["total_set"]
        assert _ops(total_set) == ["total"]
        assert set(total_set.keys) == {_key(lineage_project, "totals")}

    def test_named_assets_hold_graph_names_and_dataset_names(self, lineage):
        assert set(lineage.named_assets) == {
            "clean_set",
            "train_set",
            "total_set",
            "clean_parts_set",
            "raw_a",
            "raw_b",
            "parts",
        }


class TestMergedSets:
    def test_sets_whose_assets_depend_on_each_other_share_one_asset(self, lineage, lineage_project):
        train_set = lineage.named_assets["train_set"]
        assert _ops(train_set) == ["predict", "report", "train"]
        assert set(train_set.keys) == {_key(lineage_project, name) for name in ("model", "predictions", "summary")}
        deps = train_set.asset_deps
        assert deps[_key(lineage_project, "predictions")] == {_key(lineage_project, "model")}
        assert deps[_key(lineage_project, "summary")] == {
            _key(lineage_project, "cleaned"),
            _key(lineage_project, "predictions"),
        }

    def test_merged_asset_materializes(self, lineage, lineage_project):
        assets = [lineage.named_assets[name] for name in ("clean_set", "train_set", "raw_a", "raw_b")]
        result = materialize(
            assets,
            lineage.kedro_runs,
            resources=lineage.named_resources,
            selection=[
                _key(lineage_project, name) for name in ("cleaned", "stats_report", "model", "predictions", "summary")
            ],
        )
        assert result.success
        materialized = {event.asset_key for event in result.get_asset_materialization_events()}
        assert _key(lineage_project, "summary") in materialized
        assert (lineage_project.project_path / "data" / "summary.csv").exists()

    def test_job_that_holds_one_of_two_merged_sets_loads(self, lineage):
        job_ops = {node.name for node in lineage.named_jobs["predict_only"].graph.node_defs}
        assert job_ops == {"predict"}


class TestAssetMetadata:
    def test_dataset_metadata_reaches_the_output(self, lineage, lineage_project):
        total_set = lineage.named_assets["total_set"]
        key = _key(lineage_project, "totals")
        spec = next(spec for spec in total_set.specs if spec.key == key)
        assert spec.group_name == "reporting"
        assert spec.description == "Weekly totals"
        assert spec.metadata["owner"] == "finance"
        assert "kedro" in spec.kinds

    def test_output_with_no_catalog_description_names_its_dataset_and_node(self, lineage, lineage_project):
        clean_set = lineage.named_assets["clean_set"]
        spec = next(spec for spec in clean_set.specs if spec.key == _key(lineage_project, "cleaned"))
        assert spec.description == "Kedro dataset `cleaned`, written by node `clean`."
        op = next(op for op in clean_set.node_def.node_defs if op.name == "clean")
        assert op.output_def_named("cleaned").description == spec.description

    def test_output_uses_the_io_manager_of_its_dataset(self, lineage, lineage_project):
        key = lineage.named_assets["total_set"].get_io_manager_key_for_asset_key(_key(lineage_project, "totals"))
        assert key == "base__totals_io_manager"
        assert key in lineage.named_resources

    def _written_by(self, location, options, name):
        for asset in location.named_assets.values():
            for spec in _specs(asset):
                if spec.key == _key(options, name):
                    return spec.metadata["written_by"]
        raise KeyError(name)

    def test_written_by_one_job(self, lineage, lineage_project):
        assert self._written_by(lineage, lineage_project, "totals") == "base__etl_full (node: total)"

    def test_written_by_two_jobs(self, lineage, lineage_project):
        assert set(self._written_by(lineage, lineage_project, "cleaned").splitlines()) == {
            "base__etl_full (node: clean)",
            "base__etl_clean (node: clean)",
        }

    def test_writer_left_out_of_every_job(self, lineage, lineage_project):
        # `split_parts` writes `parts`, and no job selects it, so `parts` has no parent.
        assert self._written_by(lineage, lineage_project, "parts") == "no declared job"
        assert isinstance(lineage.named_assets["parts"], dg.AssetSpec)
        assert lineage.named_assets["parts"].deps == []

    def test_dataset_of_a_pipeline_with_no_declared_job(self, lineage_project):
        location = _load(lineage_project, translate_all=True)
        assert isinstance(location.named_assets["fit_set"], dg.AssetsDefinition)
        assert self._written_by(location, lineage_project, "fitted") == "no declared job"

    def test_pipeline_input(self, lineage, lineage_project):
        assert self._written_by(lineage, lineage_project, "raw_a") == "outside this project"


def _scenario(
    project_scenario_factory, folder, name, catalog_update=None, registry=None, jobs=None, dagster_update=None
):
    path = PARTITION_SCENARIOS / folder
    catalog = yaml.safe_load((path / "catalog.yml").read_text(encoding="utf-8"))
    catalog.update(catalog_update or {})
    dagster = yaml.safe_load((path / "dagster.yml").read_text(encoding="utf-8"))
    dagster["jobs"].update(jobs or {})
    dagster.update(dagster_update or {})
    options = KedroProjectOptions(
        catalog=catalog,
        dagster=dagster,
        pipeline_registry_py=registry or (path / "pipeline_registry.py").read_text(encoding="utf-8"),
    )
    return project_scenario_factory(options, project_name=f"node-assets-{name}")


DAILY = dg.DailyPartitionsDefinition(start_date="2024-01-01")

PARTITIONED_SALES = {
    "type": "kedro_dagster.DagsterPartitionedDataset",
    "path": "data/02_intermediate/cleaned/",
    "filename_suffix": ".csv",
    "dataset": {"type": "pandas.CSVDataset"},
    "partition": {"type": "dagster.DailyPartitionsDefinition", "start_date": "2024-01-01"},
}


class TestPartitionedAssets:
    def test_marker_is_a_nothing_output_and_a_parent_of_its_reader(self, project_scenario_factory):
        options = _scenario(
            project_scenario_factory,
            "nothing_marker",
            "marker",
            jobs={"publish_only": {"pipeline": {"pipeline_name": "sales", "node_names": ["publish"]}}},
        )
        location = _load(options)
        clean_set = location.named_assets["clean_set"]
        output, _ = clean_set.node_def.resolve_output_to_origin("sales_checked", None)
        assert output.dagster_type.is_nothing
        assert clean_set.partitions_def == DAILY
        publish = location.named_assets["publish_set"]
        assert _key(options, "sales_checked") in publish.asset_deps[_key(options, "published_sales")]
        assert {node.name for node in location.named_jobs["publish_only"].graph.node_defs} == {"publish"}

    def test_input_read_next_to_a_marker_takes_the_group_of_its_reader(self, project_scenario_factory, mocker):
        # A scenario project has no pipeline module, so every node would get the group `__none__`.
        mocker.patch("kedro_dagster.nodes._get_node_group_name", side_effect=lambda node: f"group_of_{node.name}")
        dagster = {"jobs": {"publish_only": {"pipeline": {"pipeline_name": "sales", "node_names": ["publish"]}}}}
        options = _scenario(project_scenario_factory, "nothing_marker", "marker-group", dagster_update=dagster)
        location = _load(options)
        # No translated node writes `clean_sales`, which `publish` reads next to the marker `sales_checked`.
        clean_sales = location.named_assets["clean_sales"]
        assert isinstance(clean_sales, dg.AssetSpec)
        assert clean_sales.group_name == "group_of_publish"

    def test_writer_of_all_keys_has_an_unpartitioned_asset(self, project_scenario_factory):
        registry = (PARTITION_SCENARIOS / "writer_of_all_keys" / "pipeline_registry.py").read_text(encoding="utf-8")
        registry = registry.replace(
            'pipeline = Pipeline([node(split_archive, "archive", "raw_sales", name="split_archive")])',
            'pipeline = Pipeline([node(split_archive, "archive", "raw_sales", name="split_archive")])\n'
            '    cleaning = Pipeline([node(lambda raw_sales: raw_sales, "raw_sales", "cleaned", name="clean")])',
        ).replace('return {"__default__": pipeline}', 'return {"__default__": pipeline, "cleaning": cleaning}')
        assert '"cleaning": cleaning' in registry
        options = _scenario(
            project_scenario_factory, "writer_of_all_keys", "all-keys", {"cleaned": PARTITIONED_SALES}, registry
        )
        location = _load(options, translate_all=True)
        assert location.named_assets["split_archive_set"].partitions_def is None
        clean_set = location.named_assets["clean_set"]
        assert clean_set.partitions_def == DAILY
        assert clean_set.get_partition_mapping(_key(options, "raw_sales")) is None

    def test_run_scoped_output_carries_the_definition_of_its_set(self, project_scenario_factory):
        options = _scenario(project_scenario_factory, "run_scoped_output", "run-scoped")
        clean_set = _load(options).named_assets["clean_set"]
        assert _key(options, "quality_report") in clean_set.keys
        assert clean_set.partitions_def == DAILY

    def test_weekly_asset_carries_the_declared_mapping_to_a_daily_one(self, project_scenario_factory):
        path = PARTITION_SCENARIOS / "weekly_reads_daily" / "catalog.yml"
        clean_sales = yaml.safe_load(path.read_text(encoding="utf-8"))["clean_sales"]
        clean_sales["partition_mapping"] = {
            "weekly_sales": {"type": "dagster.TimeWindowPartitionMapping", "start_offset": -1, "end_offset": -1}
        }
        options = _scenario(
            project_scenario_factory, "weekly_reads_daily", "weekly-mapping", {"clean_sales": clean_sales}
        )
        mapping = _load(options).named_assets["aggregate_set"].get_partition_mapping(_key(options, "clean_sales"))
        assert mapping == dg.TimeWindowPartitionMapping(start_offset=-1, end_offset=-1)


def test_mlflow_model_that_links_two_nodes_is_not_an_asset(project_scenario_factory, mlflow_tracking):
    catalog = {name: _csv(name) for name in LINEAGE_DATASETS if name != "model"}
    catalog["totals"] = _csv("totals")
    catalog["model"] = {"type": "kedro_mlflow.io.models.MlflowModelTrackingDataset", "flavor": "mlflow.sklearn"}
    options = project_scenario_factory(
        KedroProjectOptions(
            catalog=catalog,
            dagster={"jobs": {"etl_full": LINEAGE_JOBS["etl_full"]}},
            pipeline_registry_py=LINEAGE_REGISTRY,
        ),
        project_name="node-assets-mlflow-model",
    )
    mlflow_tracking(options)
    location = _load(options)
    # `model` links `train` and `predict`, so `train`, `predict` and `report` are one set.
    train_set = location.named_assets["train_set"]
    assert _key(options, "model") not in train_set.keys
    assert _ops(train_set) == ["predict", "report", "train"]


RANGE = "kedro_dagster.range"


def _tagged_registry(folder, *names):
    """Pipeline registry of a scenario folder in which the nodes `names` carry the range tag."""
    registry = (PARTITION_SCENARIOS / folder / "pipeline_registry.py").read_text(encoding="utf-8")
    for name in names:
        old = f'name="{name}")'
        assert old in registry
        registry = registry.replace(old, f'name="{name}", tags=["{RANGE}"])')
    return registry


class TestBackfillPolicy:
    """Task 11.2: a set whose nodes all opt in to range runs runs up to its smallest maximum in one run."""

    def test_set_of_one_node(self, project_scenario_factory):
        options = _scenario(
            project_scenario_factory,
            "per_key_node",
            "range-one",
            registry=_tagged_registry("per_key_node", "clean"),
            dagster_update={"range_runs": {"max_keys_per_run": 7}},
        )
        policy = _load(options).named_assets["clean_set"].backfill_policy
        assert policy == dg.BackfillPolicy.multi_run(max_partitions_per_run=7)

    def test_set_of_two_nodes_takes_the_smallest_maximum(self, project_scenario_factory):
        options = _scenario(
            project_scenario_factory,
            "in_memory_output",
            "range-two",
            registry=_tagged_registry("in_memory_output", "clean", "score"),
            dagster_update={
                "range_runs": {"nodes": {"clean": {"max_keys_per_run": 12}, "score": {"max_keys_per_run": 9}}}
            },
        )
        policy = _load(options).named_assets["clean_set"].backfill_policy
        assert policy == dg.BackfillPolicy.multi_run(max_partitions_per_run=9)

    def test_node_left_out_of_the_graph_does_not_count(self, project_scenario_factory):
        registry = _tagged_registry("in_memory_output", "clean", "score")
        registry = registry.replace(
            "def register_pipelines():",
            "def log_stats(sales_stats):\n    return None\n\n\ndef register_pipelines():",
        ).replace(
            'name="score", tags=["kedro_dagster.range"]),',
            'name="score", tags=["kedro_dagster.range"]),\n        node(log_stats, "sales_stats", None, name="log_stats"),',
        )
        assert 'name="log_stats"' in registry
        options = _scenario(
            project_scenario_factory,
            "in_memory_output",
            "range-left-out",
            registry=registry,
            dagster_update={"range_runs": {"max_keys_per_run": 7}},
        )
        location = _load(options)
        # `log_stats` writes nothing, so the graph leaves it out, and the asset run never executes it.
        assert "log_stats" not in location.kedro_runs.range_maxima
        assert location.named_assets["clean_set"].backfill_policy == dg.BackfillPolicy.multi_run(
            max_partitions_per_run=7
        )

    def test_set_with_a_node_that_did_not_opt_in_runs_one_key_per_run(self, project_scenario_factory):
        options = _scenario(
            project_scenario_factory,
            "in_memory_output",
            "range-partial",
            registry=_tagged_registry("in_memory_output", "clean"),
        )
        location = _load(options)
        assert location.named_assets["clean_set"].backfill_policy is None
        assert location.kedro_runs.range_maxima == {"clean": 31}
