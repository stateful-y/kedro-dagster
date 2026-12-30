# mypy: ignore-errors
"""Tests of `kedro_memory_io_manager` and the `memory_storage` block of `dagster.yml` (design D15).

The configuration tests cover task 10.4, the execution tests task 10.2. The execution
tests run under the multiprocess executor, where each node runs in its own process, so
an in-memory value crosses from one step to the next only through the IO manager.
"""

from __future__ import annotations

import pickle
from pathlib import Path

import dagster as dg
import pandas as pd
import pytest
import yaml
from kedro.framework.session import KedroSession
from kedro.framework.startup import bootstrap_project
from pydantic import ValidationError

from kedro_dagster.catalog import KEDRO_MEMORY_IO_MANAGER_KEY
from kedro_dagster.config import KedroDagsterConfig, MemoryStorageOptions, get_dagster_config
from kedro_dagster.translator import KedroProjectTranslator

from .scenarios.execution import hook_records, load_defs, write_defs
from .scenarios.project_factory import KedroProjectOptions

MULTIPROCESS_EXECUTOR = "with_kedro_hooks(dg.multiprocess_executor, location.kedro_runs)"
ASSET_JOB = "__ASSET_JOB"
KEY = "2024-01-02"
SECRET = "memory-store-secret"
CREDENTIALS = {
    "memory_store": {
        "key": "memory-store-key",
        "secret": SECRET,
        "client_kwargs": {"endpoint_url": "http://localhost:9000"},
    }
}


class TestMemoryStorageOptions:
    """Task 10.4: the model of the `memory_storage` block."""

    def test_no_block(self):
        assert KedroDagsterConfig().memory_storage is None

    def test_base_path(self):
        config = KedroDagsterConfig(memory_storage={"base_path": "s3://bucket/tmp"})
        assert config.memory_storage == MemoryStorageOptions(base_path="s3://bucket/tmp")

    def test_credentials_name(self):
        config = KedroDagsterConfig(memory_storage={"base_path": "s3://bucket/tmp", "credentials": "memory_store"})
        assert config.memory_storage.credentials == "memory_store"

    def test_misspelled_key_is_named(self):
        with pytest.raises(ValidationError) as error:
            KedroDagsterConfig(memory_storage={"base_pth": "s3://bucket/tmp"})
        assert "base_pth" in str(error.value)

    def test_credentials_need_a_base_path(self):
        with pytest.raises(ValidationError) as error:
            KedroDagsterConfig(memory_storage={"credentials": "memory_store"})
        assert "memory_storage.base_path" in str(error.value)


CHAIN_REGISTRY = """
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

NO_KEY_REGISTRY = """
import uuid

from kedro.pipeline import Pipeline, node


def clean(raw_sales):
    return raw_sales.dropna(), {"token": uuid.uuid4().hex}


def score(clean_sales, stats):
    return clean_sales.assign(token=stats["token"])


def register_pipelines():
    return {
        "__default__": Pipeline([
            node(clean, "raw_sales", ["clean_sales", "stats"], name="clean"),
            node(score, ["clean_sales", "stats"], "scored", name="score"),
        ])
    }
"""

OUTPUT_KINDS_REGISTRY = """
from kedro.pipeline import Pipeline, node


def split(raw_sales):
    return raw_sales, {"mean": 1.0}, {"rows": 2}, None


def use(clean_sales, stats, counts, checked):
    return clean_sales


def register_pipelines():
    return {
        "__default__": Pipeline([
            node(split, "raw_sales", ["clean_sales", "stats", "counts", "checked"], name="split"),
            node(use, ["clean_sales", "stats", "counts", "checked"], "scored", name="use"),
        ])
    }
"""

RAISING_IO_MANAGER = """
class RaisingIOManager(dg.IOManager):
    def handle_output(self, context, obj):
        raise RuntimeError("the io_manager resource was called")

    def load_input(self, context):
        raise RuntimeError("the io_manager resource was called")


EXTRA_ASSETS = []
"""


def _partitioned(path):
    return {
        "type": "kedro_dagster.DagsterPartitionedDataset",
        "path": path,
        "filename_suffix": ".csv",
        "dataset": {"type": "pandas.CSVDataset"},
        "partition": {"type": "dagster.DailyPartitionsDefinition", "start_date": "2024-01-01"},
    }


def _chain_options(project_scenario_factory, tmp_path, name, keyed=True, memory_storage=None):
    """Project in which `clean` writes the in-memory dataset `stats` that `score` reads."""
    if keyed:
        catalog = {
            "raw_sales": _partitioned("data/01_raw/sales/"),
            "clean_sales": _partitioned("data/02_intermediate/sales/"),
            "scored": _partitioned("data/07_model_output/sales/"),
        }
    else:
        catalog = {
            name: {"type": "pandas.CSVDataset", "filepath": f"data/{name}.csv"}
            for name in ("raw_sales", "clean_sales", "scored")
        }
    dagster = {"jobs": {"score": {"pipeline": {"pipeline_name": "__default__"}}}}
    if memory_storage is not None:
        dagster["memory_storage"] = memory_storage
    options = project_scenario_factory(
        KedroProjectOptions(
            catalog=catalog,
            dagster=dagster,
            parameters={"fail_flag": str(tmp_path / "fail")} if keyed else {},
            pipeline_registry_py=CHAIN_REGISTRY if keyed else NO_KEY_REGISTRY,
        ),
        project_name=name,
    )
    frame = pd.DataFrame({"amount": [1.0, None]})
    if keyed:
        folder = options.project_path / "data" / "01_raw" / "sales"
        folder.mkdir(parents=True, exist_ok=True)
        frame.to_csv(folder / f"{KEY}.csv", index=False)
    else:
        (options.project_path / "data").mkdir(exist_ok=True)
        frame.to_csv(options.project_path / "data" / "raw_sales.csv", index=False)
    return options


def _scored(options, keyed=True):
    data = options.project_path / "data"
    return pd.read_csv(data / "07_model_output" / "sales" / f"{KEY}.csv" if keyed else data / "scored.csv")


def _stored_token(folder, run_id, step_key="clean"):
    """Token that the `clean` step stored, read from `<folder>/<run_id>/<step_key>/stats.pickle`."""
    with (Path(folder) / run_id / step_key / "stats.pickle").open("rb") as file:
        return pickle.load(file)["token"]


def _run_job(project, instance, keyed=True, **kwargs):
    tags = {"dagster/partition": KEY} if keyed else None
    return dg.execute_job(
        project.repo.get_reconstructable_job(f"{project.env}__score"),
        instance=instance,
        tags=tags,
        raise_on_error=False,
        **kwargs,
    )


@pytest.mark.integration
class TestInMemoryValuesUnderTheMultiprocessExecutor:
    """Task 10.2: an in-memory value passes between two steps in every kind of run."""

    @pytest.mark.parametrize("keyed", [True, False], ids=["keyed", "no-key"])
    def test_job_run(self, project_scenario_factory, tmp_path, instance, keyed):
        """Scenario "no memory_storage block": the value is stored under the instance's storage folder."""
        options = _chain_options(project_scenario_factory, tmp_path, f"memory-job-{keyed}".lower(), keyed=keyed)
        project = write_defs(options.project_path, tmp_path, executor=MULTIPROCESS_EXECUTOR)

        result = _run_job(project, instance, keyed=keyed)

        assert result.success
        token = _stored_token(instance.storage_directory(), result.run_id)
        assert set(_scored(options, keyed)["token"]) == {token}

    def test_graph_backed_asset_run(self, project_scenario_factory, tmp_path, instance):
        options = _chain_options(project_scenario_factory, tmp_path, "memory-asset-run")
        project = write_defs(options.project_path, tmp_path, executor=MULTIPROCESS_EXECUTOR)
        load_defs(project)

        result = dg.execute_job(
            project.repo.get_reconstructable_job(ASSET_JOB),
            instance=instance,
            asset_selection=[dg.AssetKey(["base", "clean_sales"]), dg.AssetKey(["base", "scored"])],
            tags={"dagster/partition": KEY},
            raise_on_error=False,
        )

        assert result.success
        token = _stored_token(instance.storage_directory(), result.run_id, step_key="clean_set.clean")
        assert set(_scored(options)["token"]) == {token}

    def test_reexecution_from_the_failure_of_the_reading_node(self, project_scenario_factory, tmp_path, instance):
        options = _chain_options(project_scenario_factory, tmp_path, "memory-reexecution")
        project = write_defs(options.project_path, tmp_path, executor=MULTIPROCESS_EXECUTOR)
        (tmp_path / "fail").touch()

        failed = _run_job(project, instance)
        (tmp_path / "fail").unlink()
        rerun = _run_job(
            project, instance, reexecution_options=dg.ReexecutionOptions.from_failure(failed.run_id, instance)
        )

        assert not failed.success
        assert rerun.success
        assert [event.step_key for event in rerun.all_events if event.is_step_start] == ["score"]
        nodes = [record["node"] for record in hook_records(project) if record["hook"] == "before_node_run"]
        assert sorted(nodes) == ["clean", "score", "score"]
        token = _stored_token(instance.storage_directory(), failed.run_id)
        assert set(_scored(options)["token"]) == {token}

    def test_missing_value_fails_the_reading_step_before_its_node(self, project_scenario_factory, tmp_path, instance):
        """Scenario "value written on another host": the stored value is gone when the step reads it."""
        options = _chain_options(project_scenario_factory, tmp_path, "memory-missing")
        project = write_defs(options.project_path, tmp_path, executor=MULTIPROCESS_EXECUTOR)
        (tmp_path / "fail").touch()
        failed = _run_job(project, instance)
        (Path(instance.storage_directory()) / failed.run_id / "clean" / "stats.pickle").unlink()

        rerun = _run_job(
            project, instance, reexecution_options=dg.ReexecutionOptions.from_failure(failed.run_id, instance)
        )

        assert not rerun.success
        failure = next(event for event in rerun.all_events if event.is_step_failure)
        message = failure.event_specific_data.error.to_string()
        assert "'stats'" in message
        assert "`memory_storage.base_path`" in message
        nodes = [record["node"] for record in hook_records(project) if record["hook"] == "before_node_run"]
        assert sorted(nodes) == ["clean", "score"]

    def test_base_path_set_in_dagster_yml_receives_the_value(self, project_scenario_factory, tmp_path, instance):
        """Scenario "base path set in dagster.yml"."""
        folder = tmp_path / "memory"
        options = _chain_options(
            project_scenario_factory, tmp_path, "memory-base-path", memory_storage={"base_path": str(folder)}
        )
        project = write_defs(options.project_path, tmp_path, executor=MULTIPROCESS_EXECUTOR)

        result = _run_job(project, instance)

        assert result.success
        assert set(_scored(options)["token"]) == {_stored_token(folder, result.run_id)}
        assert not (Path(instance.storage_directory()) / result.run_id / "clean" / "stats.pickle").exists()

    def test_io_manager_resource_that_raises_does_not_affect_the_run(
        self, project_scenario_factory, tmp_path, instance
    ):
        """Scenario "io_manager resource set in definitions.py"."""
        options = _chain_options(project_scenario_factory, tmp_path, "memory-raising-io-manager")
        project = write_defs(
            options.project_path,
            tmp_path,
            executor=MULTIPROCESS_EXECUTOR,
            extra_assets=RAISING_IO_MANAGER,
            io_manager="RaisingIOManager()",
        )

        result = _run_job(project, instance)

        assert result.success
        assert set(_scored(options)["token"]) == {_stored_token(instance.storage_directory(), result.run_id)}


def _conf_project(project_scenario_factory, name, base_block, prod_block=None, credentials=None):
    """Project whose `conf/base/dagster.yml` holds `base_block`, and `conf/prod/dagster.yml` `prod_block`."""
    options = project_scenario_factory(
        KedroProjectOptions(
            catalog={"raw_sales": {"type": "pandas.CSVDataset", "filepath": "data/raw_sales.csv"}},
            dagster={"jobs": {"score": {"pipeline": {"pipeline_name": "__default__"}}}, "memory_storage": base_block},
            parameters={},
            pipeline_registry_py=NO_KEY_REGISTRY,
        ),
        project_name=name,
    )
    conf = options.project_path / "conf"
    if credentials is not None:
        (conf / "base" / "credentials.yml").write_text(yaml.safe_dump(credentials), encoding="utf-8")
    if prod_block is not None:
        (conf / "prod").mkdir(exist_ok=True)
        dagster = yaml.safe_load((conf / "base" / "dagster.yml").read_text(encoding="utf-8"))
        dagster["memory_storage"] = prod_block
        (conf / "prod" / "dagster.yml").write_text(yaml.safe_dump(dagster), encoding="utf-8")
    return options


def _translate(options, env="base"):
    bootstrap_project(options.project_path)
    session = KedroSession.create(project_path=options.project_path, env=env)
    context = session.load_context()
    location = KedroProjectTranslator(project_path=options.project_path, env=env).to_dagster()
    return get_dagster_config(context), location


def _open_storage(location, mocker, instance):
    """Initialize `kedro_memory_io_manager` and return the arguments it opened its storage with."""
    url_to_fs = mocker.patch("fsspec.core.url_to_fs", return_value=(mocker.Mock(), "root"))
    with dg.build_resources({"memory": location.named_resources[KEDRO_MEMORY_IO_MANAGER_KEY]}, instance=instance):
        pass
    return url_to_fs.call_args


def _resource_config_text(location):
    """Text of the configuration of every resource of the code location."""
    texts = []
    for resource in location.named_resources.values():
        definition = resource if isinstance(resource, dg.ResourceDefinition) else resource.get_resource_definition()
        field = definition.config_schema.as_field()
        texts.append(repr(field.default_value) if field.default_provided else "")
        texts.append(repr(field.config_type))
    return "\n".join(texts)


class TestMemoryStorageAtLoadTime:
    """Task 10.4: `memory_storage` read from `dagster.yml` and `credentials.yml` at translation."""

    def test_credentials_entry_opens_the_storage(self, project_scenario_factory, mocker, instance):
        """Scenario "credentials entry named in dagster.yml"."""
        options = _conf_project(
            project_scenario_factory,
            "memory-conf-credentials",
            {"base_path": "s3://bucket/tmp", "credentials": "memory_store"},
            credentials=CREDENTIALS,
        )
        _, location = _translate(options)

        call = _open_storage(location, mocker, instance)
        assert call.args == ("s3://bucket/tmp",)
        assert call.kwargs == CREDENTIALS["memory_store"]
        config_text = _resource_config_text(location)
        for value in ("memory-store-key", SECRET, "http://localhost:9000"):
            assert value not in config_text
        assert "kedro_memory_io_manager" in location.named_resources

    def test_credentials_entry_that_is_not_a_mapping(self, project_scenario_factory):
        options = _conf_project(
            project_scenario_factory,
            "memory-conf-not-mapping",
            {"base_path": "s3://bucket/tmp", "credentials": "memory_store"},
            credentials={"memory_store": "memory-store-secret"},
        )
        with pytest.raises(ValueError) as error:
            _translate(options)
        assert "'memory_store'" in str(error.value)
        assert "credentials.yml" in str(error.value)
        assert SECRET not in str(error.value)

    def test_unknown_credentials_entry_fails_at_load_time(self, project_scenario_factory):
        """Scenario "unknown credentials entry"."""
        options = _conf_project(
            project_scenario_factory, "memory-conf-missing", {"base_path": "s3://bucket/tmp", "credentials": "missing"}
        )
        with pytest.raises(ValueError) as error:
            _translate(options)
        assert "'missing'" in str(error.value)
        assert "credentials.yml" in str(error.value)

    def test_environment_block_replaces_the_base_block(self, project_scenario_factory, mocker, instance):
        """Scenario "environment block that sets only the base path"."""
        options = _conf_project(
            project_scenario_factory,
            "memory-conf-prod",
            {"base_path": "s3://bucket/tmp", "credentials": "memory_store"},
            prod_block={"base_path": "s3://bucket/prod"},
            credentials=CREDENTIALS,
        )
        dagster_config, location = _translate(options, env="prod")

        assert dagster_config.memory_storage == MemoryStorageOptions(base_path="s3://bucket/prod")
        call = _open_storage(location, mocker, instance)
        assert call.args == ("s3://bucket/prod",)
        assert call.kwargs == {}


FREE_MEMORY_INPUT_REGISTRY = """
from kedro.pipeline import Pipeline, node


def use(stats):
    return stats


def register_pipelines():
    return {"__default__": Pipeline([node(use, "stats", "used", name="use")])}
"""


def test_free_in_memory_input_of_a_job_uses_kedro_memory_io_manager(project_scenario_factory):
    """A job input that is in memory loads through the IO manager of in-memory values, as node inputs do."""
    options = project_scenario_factory(
        KedroProjectOptions(
            catalog={"stats": {"type": "MemoryDataset"}, "used": {"type": "MemoryDataset"}},
            dagster={"jobs": {"use_stats": {"pipeline": {"pipeline_name": "__default__"}}}},
            pipeline_registry_py=FREE_MEMORY_INPUT_REGISTRY,
        ),
        project_name="memory-free-input",
    )
    _, location = _translate(options)

    asset_layer = location.named_jobs["use_stats"].asset_layer
    (key,) = [key for key in asset_layer.asset_graph.get_all_asset_keys() if key.path[-1] == "stats"]
    assert asset_layer.get(key).io_manager_key == KEDRO_MEMORY_IO_MANAGER_KEY


def test_in_memory_outputs_use_kedro_memory_io_manager(project_scenario_factory):
    """Task 10.1: a `MemoryDataset` entry and a dataset absent from the catalog use the IO manager, a marker does not."""
    options = project_scenario_factory(
        KedroProjectOptions(
            catalog={
                "raw_sales": {"type": "pandas.CSVDataset", "filepath": "data/raw_sales.csv"},
                "clean_sales": {"type": "pandas.CSVDataset", "filepath": "data/clean_sales.csv"},
                "stats": {"type": "MemoryDataset"},
                "checked": {"type": "kedro_dagster.DagsterNothingDataset"},
                "scored": {"type": "pandas.CSVDataset", "filepath": "data/scored.csv"},
            },
            dagster={"jobs": {"kinds": {"pipeline": {"pipeline_name": "__default__"}}}},
            pipeline_registry_py=OUTPUT_KINDS_REGISTRY,
        ),
        project_name="memory-output-kinds",
    )
    _, location = _translate(options)

    split = next(op for op in location.named_jobs["kinds"].graph.node_defs if op.name == "split")
    assert split.outs["clean_sales"].io_manager_key == "base__clean_sales_io_manager"
    assert split.outs["stats"].io_manager_key == "kedro_memory_io_manager"
    assert split.outs["counts"].io_manager_key == "kedro_memory_io_manager"
    assert split.outs["checked"].dagster_type.is_nothing
