# mypy: ignore-errors

from __future__ import annotations

import base64
import datetime
import importlib
import inspect
import os
from pathlib import Path
from types import SimpleNamespace
from typing import NewType

import dagster as dg
import pandas as pd
import pytest
import yaml
from kedro.framework.project import pipelines
from kedro.framework.session import KedroSession
from kedro.framework.startup import bootstrap_project
from kedro.io import AbstractDataset, DataCatalog
from kedro.pipeline import Pipeline, node

from kedro_dagster import _partitions
from kedro_dagster import catalog as catalog_module
from kedro_dagster._partitions import plan_partitions
from kedro_dagster.catalog import CatalogTranslator, _get_dataset_preview_metadata
from kedro_dagster.datasets import DagsterPartitionedDataset
from kedro_dagster.utils import format_dataset_name, get_dataset_from_catalog
from tests.scenarios.storage import CountingFilesystem

# Local mirrors of Kedro's preview NewType aliases (kedro_datasets._typing). Only
# the annotation name matters for dispatch, so we avoid importing a private module.
TablePreview = NewType("TablePreview", dict)
ImagePreview = NewType("ImagePreview", str)
JSONPreview = NewType("JSONPreview", str)


class PreviewDataset(AbstractDataset):
    """Dataset test double exposing Kedro's preview interface."""

    def __init__(self):
        self._data = None

    def _load(self):
        return self._data

    def _save(self, data):
        self._data = data

    def _describe(self):
        return {}

    def preview(self) -> TablePreview:
        return self._data.head(2).to_dict(orient="split")


class _TypedPreviewDataset(AbstractDataset):
    """Preview test double with a configurable value, type annotation and metadata."""

    _return_type = None

    def __init__(self, value, metadata=None, raise_on_preview=False):
        self._value = value
        self.metadata = metadata
        self._raise_on_preview = raise_on_preview

    def _load(self):
        return self._value

    def _save(self, data):
        self._value = data

    def _describe(self):
        return {}

    def preview(self, **kwargs):
        if self._raise_on_preview:
            raise AssertionError("preview() should not be called when disabled")
        return self._value


class _ImagePreviewDataset(_TypedPreviewDataset):
    def preview(self, **kwargs) -> ImagePreview:
        return super().preview(**kwargs)


class _JSONPreviewDataset(_TypedPreviewDataset):
    def preview(self, **kwargs) -> JSONPreview:
        return super().preview(**kwargs)


class _TablePreviewDataset(_TypedPreviewDataset):
    def preview(self, **kwargs) -> TablePreview:
        return super().preview(**kwargs)


class TestDatasetPreviewMetadata:
    """Unit tests for preview-type dispatch and the large-dataset opt-out."""

    def test_image_preview_renders_as_data_uri(self):
        value = "aGVsbG8="  # base64 payload
        metadata = _get_dataset_preview_metadata(_ImagePreviewDataset(value))
        md = metadata["kedro_dataset_preview"]
        assert isinstance(md, dg.MarkdownMetadataValue)
        assert f"data:image/png;base64,{value}" in md.md_str

    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            (b"\x89PNG\r\n\x1a\n\x00\x00", "![preview](data:image/png;base64,"),
            (b"\xff\xd8\xff\xe0\x00\x10JFIF", "![preview](data:image/jpeg;base64,"),
            (b"GIF89a\x01\x00", "![preview](data:image/gif;base64,"),
            (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "![preview](data:image/webp;base64,"),
            (b"<svg xmlns='http://www.w3.org/2000/svg'>", "![preview](data:image/svg+xml;base64,"),
            (b"<?xml version='1.0'?>\n<svg>", "![preview](data:image/svg+xml;base64,"),
        ],
    )
    def test_image_preview_sniffs_non_png_formats(self, header, expected):
        """MatplotlibDataset.preview() encodes whatever format was saved (svg/pdf/jpg/...),
        so the data URI media type must follow the real magic bytes, not a hardcoded PNG."""
        payload = base64.b64encode(header + b"\x00" * 16).decode()
        metadata = _get_dataset_preview_metadata(_ImagePreviewDataset(payload))
        md = metadata["kedro_dataset_preview"]
        assert isinstance(md, dg.MarkdownMetadataValue)
        assert md.md_str == f"{expected}{payload})"

    def test_image_preview_pdf_renders_as_link_not_broken_image(self):
        payload = base64.b64encode(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3").decode()
        metadata = _get_dataset_preview_metadata(_ImagePreviewDataset(payload))
        md = metadata["kedro_dataset_preview"]
        assert isinstance(md, dg.MarkdownMetadataValue)
        assert md.md_str == f"[preview.pdf](data:application/pdf;base64,{payload})"

    def test_json_preview_is_parsed_into_structured_metadata(self):
        metadata = _get_dataset_preview_metadata(_JSONPreviewDataset('{"a": 1, "b": [2, 3]}'))
        md = metadata["kedro_dataset_preview"]
        assert isinstance(md, dg.JsonMetadataValue)
        assert md.data == {"a": 1, "b": [2, 3]}

    def test_table_preview_coerces_non_serialisable_values(self):
        table = {"columns": ["d"], "data": [[datetime.date(2026, 7, 12)]]}
        metadata = _get_dataset_preview_metadata(_TablePreviewDataset(table))
        md = metadata["kedro_dataset_preview"]
        assert isinstance(md, dg.JsonMetadataValue)
        assert md.data["data"] == [["2026-07-12"]]

    def test_preview_can_be_disabled_via_metadata(self):
        dataset = _ImagePreviewDataset("x", metadata={"kedro-viz": {"preview": False}}, raise_on_preview=True)
        assert _get_dataset_preview_metadata(dataset) == {}

    def test_preview_args_are_forwarded(self):
        captured = {}

        class _Dataset(_TypedPreviewDataset):
            def preview(self, **kwargs) -> TablePreview:
                captured.update(kwargs)
                return {"columns": ["a"], "data": [[1]]}

        dataset = _Dataset({}, metadata={"kedro-viz": {"preview_args": {"nrows": 3}}})
        _get_dataset_preview_metadata(dataset)
        assert captured == {"nrows": 3}


class TestCatalogTranslatorScenarios:
    """Tests for CatalogTranslator across diverse scenarios and dataset types."""

    @pytest.mark.parametrize(
        "env_fixture",
        [
            "kedro_project_exec_filebacked_base",
            "kedro_project_multiple_inputs_local",
            "kedro_project_multiple_outputs_tuple_base",
            "kedro_project_multiple_outputs_dict_local",
            "kedro_project_no_outputs_node_base",
            "kedro_project_nothing_assets_local",
        ],
    )
    def test_covers_scenarios(self, request, env_fixture):
        """Test CatalogTranslator across diverse scenarios and assert core invariants."""
        options = request.getfixturevalue(env_fixture)
        project_path = options.project_path
        env = options.env

        bootstrap_project(project_path)
        session = KedroSession.create(project_path=project_path, env=env)
        context = session.load_context()

        pipeline = pipelines.get("__default__")
        translator = CatalogTranslator(
            catalog=context.catalog,
            pipelines=[pipeline],
            hook_manager=context._hook_manager,
            env=env,
        )

        named_io_managers = translator.to_dagster()

        assert isinstance(named_io_managers, dict)

        with open(project_path / "conf" / env / "catalog.yml", encoding="utf-8") as f:
            options_catalog = yaml.safe_load(f)

        for ds_name, ds_cfg in options_catalog.items():
            ds_type = ds_cfg.get("type")
            asset_name = format_dataset_name(ds_name)
            if ds_type == "pandas.CSVDataset":
                assert f"{env}__{asset_name}_io_manager" in named_io_managers
            elif ds_type == "MemoryDataset":
                assert f"{env}__{asset_name}_io_manager" not in named_io_managers
            elif ds_type == "kedro_dagster.datasets.DagsterNothingDataset":
                assert f"{env}__{ds_name}_io_manager" not in named_io_managers


class TestCatalogTranslatorIOManagers:
    """Tests for IO manager creation, configuration, and roundtrip behavior."""

    @pytest.mark.parametrize(
        "kedro_project_scenario_env",
        [("exec_filebacked", "base"), ("exec_filebacked", "local")],
        indirect=True,
    )
    def test_builds_configurable_io_managers(self, kedro_project_scenario_env):
        """Ensure IO managers are created with expected names, types and config."""
        options = kedro_project_scenario_env
        project_path = options.project_path
        package_name = options.package_name
        env = options.env

        bootstrap_project(project_path)
        session = KedroSession.create(project_path=project_path, env=env)
        context = session.load_context()

        project_module = importlib.import_module("kedro.framework.project")
        project_module.configure_project(package_name)

        pipeline = pipelines.get("__default__")
        translator = CatalogTranslator(
            catalog=context.catalog,
            pipelines=[pipeline],
            hook_manager=context._hook_manager,
            env=env,
        )

        named_io_managers = translator.to_dagster()

        with open(project_path / "conf" / env / "catalog.yml", encoding="utf-8") as f:
            options_catalog = yaml.safe_load(f)

        for ds_name, ds_cfg in options_catalog.items():
            ds_type = ds_cfg.get("type")
            if ds_type != "pandas.CSVDataset":
                continue

            asset_name = format_dataset_name(ds_name)
            key = f"{env}__{asset_name}_io_manager"
            assert key in named_io_managers, f"Missing IO manager for {ds_name}"

            io_manager = named_io_managers[key]

            assert hasattr(io_manager, "handle_output") and callable(io_manager.handle_output)
            assert hasattr(io_manager, "load_input") and callable(io_manager.load_input)

            assert getattr(io_manager, "dataset", None) == "CSVDataset"

            if "filepath" in ds_cfg:
                io_fp = getattr(io_manager, "filepath", None)
                rel_fp = ds_cfg["filepath"]
                abs_fp = str((project_path / rel_fp).resolve())
                assert io_fp.replace("\\", "/") in {rel_fp.replace("\\", "/"), abs_fp.replace("\\", "/")}

            assert ds_name in (getattr(io_manager.__class__, "__doc__", "") or "")

    def test_handle_output_attaches_dataset_preview_metadata(self, mocker):
        """Datasets exposing preview() should add preview metadata to Dagster outputs."""

        def make_output():
            return pd.DataFrame({"value": [1, 2, 3]})

        dataset = PreviewDataset()
        catalog = DataCatalog(datasets={"preview_data": dataset})
        pipeline = Pipeline([node(make_output, None, "preview_data", name="make_output")])
        translator = CatalogTranslator(
            catalog=catalog,
            pipelines=[pipeline],
            hook_manager=mocker.Mock(),
            env="base",
        )

        named_io_managers = translator.to_dagster()
        io_manager = named_io_managers["base__preview_data_io_manager"]

        context = mocker.Mock()
        context.op_def.name = "unmapped_op"
        context.op_def.tags = {}
        context.has_asset_partitions = False
        context.has_partition_key = False

        io_manager.handle_output(context, make_output())

        context.add_output_metadata.assert_called_once()
        metadata = context.add_output_metadata.call_args.args[0]
        assert set(metadata) == {"kedro_dataset_preview"}
        assert isinstance(metadata["kedro_dataset_preview"], dg.MetadataValue)

    @pytest.mark.parametrize(
        "kedro_project_scenario_env",
        [("exec_filebacked", "base"), ("exec_filebacked", "local")],
        indirect=True,
    )
    def test_roundtrip_matches_dataset(self, kedro_project_scenario_env):
        """Saving/loading via the IO manager should match the underlying Kedro dataset."""
        options = kedro_project_scenario_env
        project_path = options.project_path
        package_name = options.package_name
        env = options.env

        bootstrap_project(project_path)
        session = KedroSession.create(project_path=project_path, env=env)
        context = session.load_context()

        project_module = importlib.import_module("kedro.framework.project")
        project_module.configure_project(package_name)

        pipeline = pipelines.get("__default__")
        translator = CatalogTranslator(
            catalog=context.catalog,
            pipelines=[pipeline],
            hook_manager=context._hook_manager,
            env=env,
        )
        named_io_managers = translator.to_dagster()

        with open(project_path / "conf" / env / "catalog.yml", encoding="utf-8") as f:
            options_catalog = yaml.safe_load(f)

        @dg.op(name="dummy_node")
        def _noop():
            return None

        op_def = _noop

        df_to_write = pd.DataFrame({"a": [1, 2, 3]})

        for ds_name, ds_cfg in options_catalog.items():
            if ds_cfg.get("type") != "pandas.CSVDataset":
                continue

            asset_name = format_dataset_name(ds_name)
            key = f"{env}__{asset_name}_io_manager"
            assert key in named_io_managers
            io_manager = named_io_managers[key]

            out_ctx = dg.build_output_context(op_def=op_def, name="result")
            io_manager.handle_output(out_ctx, df_to_write)

            dataset = get_dataset_from_catalog(context.catalog, ds_name)
            assert dataset is not None, "Expected dataset to be present in catalog"
            df_via_dataset = dataset.load()

            upstream_out_ctx = dg.build_output_context(op_def=op_def, name="result")
            in_ctx = dg.build_input_context(op_def=op_def, upstream_output=upstream_out_ctx)
            df_via_io_manager = io_manager.load_input(in_ctx)

            assert list(df_via_dataset.columns) == list(df_to_write.columns)
            assert list(df_via_io_manager.columns) == list(df_to_write.columns)
            assert df_via_dataset.equals(df_to_write)
            assert df_via_io_manager.equals(df_to_write)

    @pytest.mark.parametrize(
        "kedro_project_scenario_env",
        [("exec_filebacked", "base"), ("exec_filebacked", "local")],
        indirect=True,
    )
    def test_dataset_config_contains_parameters(self, kedro_project_scenario_env):
        """The dataset config built by CatalogTranslator should reflect dataset._describe()."""
        options = kedro_project_scenario_env
        project_path = options.project_path
        package_name = options.package_name
        env = options.env

        bootstrap_project(project_path)
        session = KedroSession.create(project_path=project_path, env=env)
        context = session.load_context()

        project_module = importlib.import_module("kedro.framework.project")
        project_module.configure_project(package_name)

        pipeline = pipelines.get("__default__")
        translator = CatalogTranslator(
            catalog=context.catalog,
            pipelines=[pipeline],
            hook_manager=context._hook_manager,
            env=env,
        )

        with open(project_path / "conf" / env / "catalog.yml", encoding="utf-8") as f:
            options_catalog = yaml.safe_load(f)

        for ds_name, ds_cfg in options_catalog.items():
            if ds_cfg.get("type") != "pandas.CSVDataset":
                continue
            dataset = get_dataset_from_catalog(context.catalog, ds_name)
            assert dataset is not None, "Expected dataset to be present in catalog"

            cfg_model = translator._create_dataset_config(dataset)
            cfg = cfg_model()

            assert cfg.dataset == dataset.__class__.__name__ == "CSVDataset"

            described = dataset._describe()
            for key, val in described.items():
                if key == "version":
                    continue
                expected = str(val) if hasattr(val, "__fspath__") or "PosixPath" in type(val).__name__ else val
                assert hasattr(cfg, key)
                actual = getattr(cfg, key)
                if hasattr(actual, "model_dump"):
                    actual = actual.model_dump()
                if isinstance(actual, str) and isinstance(expected, str) and ("/" in expected or "\\" in expected):
                    assert Path(actual) == Path(expected)
                else:
                    assert actual == expected


DAILY = {"type": "DailyPartitionsDefinition", "start_date": "2024-06-01"}
WEEKLY = {"type": "WeeklyPartitionsDefinition", "start_date": "2024-06-02"}
STATIC = {"type": "StaticPartitionsDefinition", "partition_keys": ["p1", "p2"]}
HOURLY = {"type": "HourlyPartitionsDefinition", "start_date": "2020-01-01-0000", "fmt": "%Y-%m-%d-%H%M"}
OFFSET = {"type": "TimeWindowPartitionMapping", "start_offset": -1, "end_offset": -1}
NOW = datetime.datetime(2024, 6, 12, 12, 0, tzinfo=datetime.UTC)  # a Wednesday


def _identity(*args):
    return args[0] if args else None


def _frame(value):
    return pd.DataFrame({"v": [value]})


class _Stored(AbstractDataset):
    """Persisted dataset double that keeps what it saves."""

    def __init__(self, data=None, metadata=None):
        self.data = data
        self.metadata = metadata

    def _load(self):
        return self.data

    def _save(self, data):
        self.data = data

    def _describe(self):
        return {}


class MlflowModelTrackingDataset(_Stored):
    """Same class name as the kedro-mlflow model tracking dataset."""


def _partitioned(path: Path, definition: dict, **kwargs) -> DagsterPartitionedDataset:
    return DagsterPartitionedDataset(
        path=str(path), dataset={"type": "pandas.CSVDataset"}, partition=definition, filename_suffix=".csv", **kwargs
    )


def _translate(nodes, datasets, mlflow_config=None):
    """Return the IO managers of a one-job project, and the mocked hook manager."""
    from unittest.mock import Mock

    catalog = DataCatalog(datasets=datasets)
    full = Pipeline(nodes)
    plan = plan_partitions(full, catalog, {"job": full}, [n.name for n in full.nodes])
    hook_manager = Mock()
    translator = CatalogTranslator(
        catalog=catalog,
        pipelines=[full],
        hook_manager=hook_manager,
        env="base",
        partition_plan=plan,
        mlflow_config=mlflow_config,
    )
    io_managers = translator.to_dagster()
    return (lambda name: io_managers[f"base__{name}_io_manager"]), hook_manager


def _op(name):
    @dg.op(name=name)
    def _fn():
        return None

    return _fn


def _output_context(node_name, key=None, **kwargs):
    return dg.build_output_context(op_def=_op(node_name), name="result", partition_key=key, **kwargs)


def _input_context(node_name, key=None, **kwargs):
    return dg.build_input_context(op_def=_op(node_name), partition_key=key, **kwargs)


def _events(context):
    return [(event.asset_key.to_user_string(), event.partition) for event in context.get_logged_events()]


def _loaded(data):
    return {key: loader().to_dict("list") for key, loader in data.items()}


@pytest.fixture
def daily_chain(tmp_path):
    """`clean` reads the daily `raw` and writes the daily `cleaned`."""
    raw = _partitioned(tmp_path / "raw", DAILY)
    raw.save_partitions({"2024-06-04": _frame(4), "2024-06-05": _frame(5)})
    datasets = {"raw": raw, "cleaned": _partitioned(tmp_path / "cleaned", DAILY)}
    manager, hook_manager = _translate([node(_identity, "raw", "cleaned", name="clean")], datasets)
    return manager, hook_manager, tmp_path


class TestKeyedAccess:
    """Task 4.4: a keyed run reads and writes the partitions of its key."""

    def test_keyed_run_reads_the_partition_of_its_key(self, daily_chain):
        manager, _, _ = daily_chain
        data = manager("raw").load_input(_input_context("clean", "2024-06-05"))
        assert _loaded(data) == {"2024-06-05": {"v": [5]}}

    def test_keyed_run_writes_the_partition_of_its_key(self, daily_chain):
        manager, _, tmp_path = daily_chain
        manager("cleaned").handle_output(_output_context("clean", "2024-06-05"), {"2024-06-05": _frame(5)})
        assert sorted(path.name for path in (tmp_path / "cleaned").iterdir()) == ["2024-06-05.csv"]

    @pytest.mark.parametrize("days", [["05"], ["05", "06"]], ids=["key", "range"])
    def test_run_keeps_the_other_partitions_when_overwrite_is_true(self, tmp_path, request, days):
        """Only a run with no key removes the partitions that it does not write."""
        cleaned = _partitioned(tmp_path / "cleaned", DAILY, overwrite=True)
        cleaned.save_partitions({"2024-06-04": _frame(4)})
        datasets = {"raw": _partitioned(tmp_path / "raw", DAILY), "cleaned": cleaned}
        manager, _ = _translate([node(_identity, "raw", "cleaned", name="clean")], datasets)
        keys = [f"2024-06-{day}" for day in days]
        if len(keys) > 1:
            request.getfixturevalue("range_run")(keys[0], keys[-1])
        context = _output_context("clean", keys[0] if len(keys) == 1 else None)
        manager("cleaned").handle_output(context, {key: _frame(1) for key in keys})
        assert sorted(path.stem for path in (tmp_path / "cleaned").iterdir()) == ["2024-06-04", *keys]

    def test_run_with_no_key_reads_every_stored_partition(self, daily_chain):
        manager, _, _ = daily_chain
        data = manager("raw").load_input(_input_context("clean"))
        assert sorted(data) == ["2024-06-04", "2024-06-05"]

    def test_run_with_no_key_writes_every_returned_partition(self, daily_chain):
        manager, _, tmp_path = daily_chain
        manager("cleaned").handle_output(_output_context("clean"), {"2024-06-04": _frame(4), "2024-06-05": _frame(5)})
        assert sorted(path.name for path in (tmp_path / "cleaned").iterdir()) == ["2024-06-04.csv", "2024-06-05.csv"]

    def test_weekly_run_reads_seven_days(self, tmp_path):
        cleaned = _partitioned(tmp_path / "cleaned", DAILY)
        cleaned.save_partitions({f"2024-06-0{day}": _frame(day) for day in range(2, 9)})
        datasets = {"cleaned": cleaned, "weekly_agg": _partitioned(tmp_path / "weekly", WEEKLY)}
        manager, _ = _translate([node(_identity, "cleaned", "weekly_agg", name="agg")], datasets)
        data = manager("cleaned").load_input(_input_context("agg", "2024-06-02"))
        assert sorted(data) == [f"2024-06-0{day}" for day in range(2, 9)]

    def test_hourly_keyed_run_lists_nothing_and_enumerates_no_key(self, tmp_path, monkeypatch):
        raw = _partitioned(tmp_path / "raw", HOURLY)
        cleaned = _partitioned(tmp_path / "cleaned", HOURLY)
        raw.save_partitions({"2024-03-05-1300": _frame(1)})
        manager, _ = _translate([node(_identity, "raw", "cleaned", name="clean")], {"raw": raw, "cleaned": cleaned})
        monkeypatch.setattr(
            dg.TimeWindowPartitionsDefinition,
            "get_partition_keys",
            lambda *args, **kwargs: pytest.fail("the keys of a definition were enumerated"),
        )
        # Both datasets use one local filesystem object, so one counter sees the calls of both.
        counter = CountingFilesystem(raw, monkeypatch)

        data = manager("raw").load_input(_input_context("clean", "2024-03-05-1300"))
        assert counter.calls == ["exists"]
        counter.calls.clear()
        manager("cleaned").handle_output(_output_context("clean", "2024-03-05-1300"), {"2024-03-05-1300": _frame(2)})

        assert list(data) == ["2024-03-05-1300"]
        assert counter.calls == []
        assert (tmp_path / "cleaned" / "2024-03-05-1300.csv").is_file()


@pytest.fixture
def range_run(monkeypatch):
    """Return a callable that makes every built context a context of a range run.

    A context built outside a run has no step context, so the function that reads the
    range from the step context is replaced. The execution tests read it from real runs.
    """

    def set_range(start, end):
        key_range = dg.PartitionKeyRange(start, end)
        monkeypatch.setattr(catalog_module, "_get_step_partition_key_range", lambda context: key_range)

    return set_range


class TestRangeAccess:
    """Task 11.4: a range run reads the union of the selections of its keys and writes exactly its keys."""

    def test_same_key_read(self, daily_chain, range_run):
        manager, _, tmp_path = daily_chain
        # The days on both sides of the range are not read.
        _partitioned(tmp_path / "raw", DAILY).save_partitions({"2024-06-03": _frame(3), "2024-06-06": _frame(6)})
        range_run("2024-06-04", "2024-06-05")
        assert sorted(manager("raw").load_input(_input_context("clean"))) == ["2024-06-04", "2024-06-05"]

    def test_shifted_read_over_three_days(self, tmp_path, range_run):
        raw = _partitioned(tmp_path / "raw", DAILY, partition_mapping={"cleaned": OFFSET})
        raw.save_partitions({f"2024-06-0{day}": _frame(day) for day in range(1, 6)})
        manager, _ = _translate(
            [node(_identity, "raw", "cleaned", name="clean")],
            {"raw": raw, "cleaned": _partitioned(tmp_path / "cleaned", DAILY)},
        )
        range_run("2024-06-03", "2024-06-05")
        assert sorted(manager("raw").load_input(_input_context("clean"))) == ["2024-06-02", "2024-06-03", "2024-06-04"]

    def test_weekly_range_of_two_weeks_reads_fourteen_days(self, tmp_path, range_run):
        cleaned = _partitioned(tmp_path / "cleaned", DAILY)
        stored = [(datetime.date(2024, 5, 26) + datetime.timedelta(days=offset)).isoformat() for offset in range(28)]
        cleaned.save_partitions({day: _frame(1) for day in stored})
        # The week before and the week after the range are not read.
        days = stored[7:21]
        datasets = {"cleaned": cleaned, "weekly_agg": _partitioned(tmp_path / "weekly", WEEKLY)}
        manager, _ = _translate([node(_identity, "cleaned", "weekly_agg", name="agg")], datasets)
        range_run("2024-06-02", "2024-06-09")
        assert sorted(manager("cleaned").load_input(_input_context("agg"))) == days

    def test_missing_day_inside_the_range_fails(self, daily_chain, range_run):
        manager, _, _ = daily_chain
        range_run("2024-06-03", "2024-06-05")
        with pytest.raises(ValueError) as error:
            manager("raw").load_input(_input_context("clean"))
        message = str(error.value)
        for text in (
            "'raw'",
            "the 3 keys of the range '2024-06-03' to '2024-06-05'",
            "1 of them are missing",
            "'2024-06-03'",
        ):
            assert text in message

    def test_write_of_every_key(self, daily_chain, range_run):
        manager, _, tmp_path = daily_chain
        range_run("2024-06-04", "2024-06-05")
        context = _output_context("clean")
        manager("cleaned").handle_output(context, {"2024-06-04": _frame(4), "2024-06-05": _frame(5)})
        assert sorted(path.name for path in (tmp_path / "cleaned").iterdir()) == ["2024-06-04.csv", "2024-06-05.csv"]
        assert _events(context) == [("base/cleaned", "2024-06-04"), ("base/cleaned", "2024-06-05")]

    @pytest.mark.parametrize(
        ("returned", "texts"),
        [
            (["2024-06-04"], ["Missing: '2024-06-05'", "Not in the range: no key"]),
            (["2024-06-04", "2024-06-05", "2024-06-06"], ["Missing: no key", "Not in the range: '2024-06-06'"]),
        ],
        ids=["one-key-too-few", "extra-key"],
    )
    def test_write_of_other_keys_fails_before_any_file_is_written(self, daily_chain, range_run, returned, texts):
        manager, _, tmp_path = daily_chain
        range_run("2024-06-04", "2024-06-05")
        context = _output_context("clean")
        with pytest.raises(ValueError) as error:
            manager("cleaned").handle_output(context, {key: _frame(1) for key in returned})
        for text in ["'cleaned'", "the 2 keys of the range '2024-06-04' to '2024-06-05'", *texts]:
            assert text in str(error.value)
        assert not (tmp_path / "cleaned").exists()
        assert _events(context) == []


class TestReadCheck:
    """Task 4.5: a run fails when a partition it reads is missing, unless the dataset allows it."""

    def _weekly(self, tmp_path, **kwargs):
        cleaned = _partitioned(tmp_path / "cleaned", DAILY, **kwargs)
        cleaned.save_partitions({f"2024-06-0{day}": _frame(day) for day in range(2, 7)})
        datasets = {"cleaned": cleaned, "weekly_agg": _partitioned(tmp_path / "weekly", WEEKLY)}
        manager, _ = _translate([node(_identity, "cleaned", "weekly_agg", name="agg")], datasets)
        return manager("cleaned")

    def test_incomplete_week_fails(self, tmp_path):
        with pytest.raises(ValueError) as error:
            self._weekly(tmp_path).load_input(_input_context("agg", "2024-06-02"))
        message = str(error.value)
        for text in ("'cleaned'", "reads 7 partition(s)", "2 of them are missing", "'2024-06-07'", "'2024-06-08'"):
            assert text in message

    def test_incomplete_week_with_missing_partitions_allowed(self, tmp_path):
        manager = self._weekly(tmp_path, allow_missing_partitions=True)
        data = manager.load_input(_input_context("agg", "2024-06-02"))
        assert sorted(data) == [f"2024-06-0{day}" for day in range(2, 7)]

    def test_key_unknown_to_a_dynamic_upstream_dataset(self, tmp_path):
        batches = _partitioned(
            tmp_path / "batches",
            {"type": "DynamicPartitionsDefinition", "name": "batches"},
            partition_mapping={"files_out": {"type": "IdentityPartitionMapping"}},
        )
        files_out = _partitioned(tmp_path / "files", {"type": "DynamicPartitionsDefinition", "name": "files"})
        manager, _ = _translate(
            [node(_identity, "batches", "files_out", name="convert")], {"batches": batches, "files_out": files_out}
        )
        instance = dg.DagsterInstance.ephemeral()
        instance.add_dynamic_partitions("files", ["f3"])
        with pytest.raises(ValueError) as error:
            manager("batches").load_input(_input_context("convert", "f3", instance=instance))
        assert "'batches'" in str(error.value)
        assert "'f3'" in str(error.value)

    def test_daily_run_that_reads_a_week_that_is_not_finished(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_partitions, "_current_time", lambda: NOW)
        weekly = _partitioned(tmp_path / "weekly", WEEKLY)
        weekly.save_partitions({"2024-06-02": _frame(1)})
        datasets = {"weekly_agg": weekly, "daily_view": _partitioned(tmp_path / "daily", DAILY)}
        manager, _ = _translate([node(_identity, "weekly_agg", "daily_view", name="view")], datasets)
        run_key = (NOW - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        with pytest.raises(ValueError) as error:
            manager("weekly_agg").load_input(_input_context("view", run_key))
        assert "'weekly_agg'" in str(error.value)
        assert "'2024-06-09'" in str(error.value)

    @pytest.mark.parametrize("allow_missing", [False, True])
    def test_static_mapping_that_selects_no_key(self, tmp_path, allow_missing):
        mapping = {"type": "StaticPartitionMapping", "downstream_partition_keys_by_upstream_partition_key": {"a": "p1"}}
        raw = _partitioned(
            tmp_path / "raw",
            {"type": "StaticPartitionsDefinition", "partition_keys": ["a"]},
            partition_mapping={"cleaned": mapping},
            allow_missing_partitions=True,
        )
        manager, _ = _translate(
            [node(_identity, "raw", "cleaned", name="clean")],
            {"raw": raw, "cleaned": _partitioned(tmp_path / "c", STATIC)},
        )
        # The load-time plan rejects this mapping unless missing partitions are allowed. The read check
        # is the second line of defence, for a dataset whose option changes after the project loaded.
        raw._allow_missing_partitions = allow_missing
        if allow_missing:
            assert manager("raw").load_input(_input_context("clean", "p2")) == {}
            return
        with pytest.raises(ValueError) as error:
            manager("raw").load_input(_input_context("clean", "p2"))
        message = str(error.value)
        for text in ("'clean'", "'raw'", "the run key 'p2'", "the partition mapping selects none"):
            assert text in message

    def test_first_key_with_an_offset_of_minus_one_day_reads_nothing(self, tmp_path):
        raw = _partitioned(tmp_path / "raw", DAILY, partition_mapping={"cleaned": OFFSET})
        manager, _ = _translate(
            [node(_identity, "raw", "cleaned", name="clean")],
            {"raw": raw, "cleaned": _partitioned(tmp_path / "cleaned", DAILY)},
        )
        assert manager("raw").load_input(_input_context("clean", "2024-06-01")) == {}


class TestWriteCheck:
    """Task 4.6: a keyed run writes exactly its key, and writes nothing otherwise."""

    def test_two_returned_keys_fail_before_any_file_is_written(self, daily_chain):
        manager, _, tmp_path = daily_chain
        context = _output_context("clean", "2024-06-05")
        with pytest.raises(ValueError) as error:
            manager("cleaned").handle_output(context, {"2024-06-04": _frame(4), "2024-06-05": _frame(5)})
        message = str(error.value)
        for text in ("'cleaned'", "'2024-06-04'", "'2024-06-05'"):
            assert text in message
        assert not (tmp_path / "cleaned").exists()
        assert _events(context) == []

    @pytest.mark.parametrize("key", [pd.Timestamp("2024-06-05"), datetime.date(2024, 6, 5), 20240605])
    @pytest.mark.parametrize("run_key", ["2024-06-05", None], ids=["key", "no-key"])
    def test_key_that_is_not_a_string_fails_before_any_file_is_written(self, daily_chain, key, run_key):
        manager, _, tmp_path = daily_chain
        with pytest.raises(ValueError) as error:
            manager("cleaned").handle_output(_output_context("clean", run_key), {key: _frame(5)})
        message = str(error.value)
        for text in ("Node 'clean'", "not strings", "'cleaned'", repr(key)):
            assert text in message
        assert ("the run key '2024-06-05'" in message) is (run_key is not None)
        assert not (tmp_path / "cleaned").exists()

    def test_empty_dictionary_fails(self, daily_chain):
        manager, _, tmp_path = daily_chain
        with pytest.raises(ValueError) as error:
            manager("cleaned").handle_output(_output_context("clean", "2024-06-05"), {})
        assert "'cleaned'" in str(error.value)
        assert "no key" in str(error.value)
        assert not (tmp_path / "cleaned").exists()

    def test_second_output_with_wrong_keys(self, tmp_path):
        raw = _partitioned(tmp_path / "raw", DAILY)
        datasets = {
            "raw": raw,
            "cleaned": _partitioned(tmp_path / "cleaned", DAILY),
            "flags": _partitioned(tmp_path / "flags", DAILY),
        }
        manager, _ = _translate([node(_identity, "raw", ["cleaned", "flags"], name="clean")], datasets)
        first = _output_context("clean", "2024-06-05")
        manager("cleaned").handle_output(first, {"2024-06-05": _frame(5)})
        with pytest.raises(ValueError):
            manager("flags").handle_output(
                _output_context("clean", "2024-06-05"), {"2024-06-04": _frame(4), "2024-06-05": _frame(5)}
            )
        assert (tmp_path / "cleaned" / "2024-06-05.csv").is_file()
        assert _events(first) == [("base/cleaned", "2024-06-05")]
        assert not (tmp_path / "flags").exists()


class TestKeyCheckOfARunWithNoKey:
    """A Dagster run with no key writes only keys of a static or time-window definition, and never a key
    that would be stored outside the dataset path.
    """

    def _split(self, tmp_path, definition):
        datasets = {"archive": _Stored(), "parts": _partitioned(tmp_path / "parts", definition)}
        manager, _ = _translate([node(_identity, "archive", "parts", name="split")], datasets)
        return manager("parts")

    def test_key_outside_a_static_definition_fails_before_any_file_is_written(self, tmp_path):
        context = _output_context("split")
        with pytest.raises(ValueError) as error:
            self._split(tmp_path, STATIC).handle_output(context, {"p1": _frame(1), "p9": _frame(9)})
        message = str(error.value)
        for text in ("'split'", "'parts'", "'p9'", "static 'p1', 'p2'"):
            assert text in message
        assert not (tmp_path / "parts").exists()
        assert _events(context) == []

    def test_key_of_a_day_that_has_not_ended_fails(self, tmp_path):
        today = datetime.datetime.now(tz=datetime.UTC).strftime("%Y-%m-%d")
        with pytest.raises(ValueError) as error:
            self._split(tmp_path, DAILY).handle_output(_output_context("split"), {today: _frame(1)})
        assert f"'{today}'" in str(error.value)
        assert not (tmp_path / "parts").exists()

    @pytest.mark.parametrize("key", ["../other", "/tmp/other", "a/../../other", "C:\\other"])
    def test_key_outside_the_dataset_path_fails_before_any_file_is_written(self, tmp_path, key):
        dynamic = {"type": "DynamicPartitionsDefinition", "name": "files"}
        manager = self._split(tmp_path / "data", dynamic)
        with pytest.raises(ValueError) as error:
            manager.handle_output(_output_context("split"), {"f1": _frame(1), key: _frame(2)})
        message = str(error.value)
        # The traceback keeps the output context, whose instance logs errors if it is collected late.
        del error
        for text in (f"'{key}'", "'parts'", "outside the dataset path"):
            assert text in message
        assert not (tmp_path / "data" / "parts").exists()
        assert not (tmp_path / "other").exists()

    @pytest.mark.parametrize("character", ["\t", "\n", "\r", "\x00", "\x7f"])
    def test_key_with_a_control_character_fails_before_any_file_is_written(self, tmp_path, character):
        """The URL parser removes a tab or a newline, which turns `.<tab>.` into `..` under a path with a protocol."""
        parts = DagsterPartitionedDataset(
            path=f"file://{(tmp_path / 'data').as_posix()}",
            dataset={"type": "pandas.CSVDataset"},
            partition={"type": "DynamicPartitionsDefinition", "name": "files"},
            filename_suffix=".csv",
        )
        manager, _ = _translate(
            [node(_identity, "archive", "parts", name="split")], {"archive": _Stored(), "parts": parts}
        )
        with pytest.raises(ValueError) as error:
            manager("parts").handle_output(_output_context("split"), {f".{character}./escaped": _frame(1)})
        message = str(error.value)
        assert "control character" in message
        assert repr(f".{character}./escaped") in message
        assert not (tmp_path / "escaped.csv").exists()
        assert not (tmp_path / "data").exists()

    @pytest.mark.skipif(os.name == "nt", reason="Windows does not accept a colon in a file name")
    def test_key_with_one_letter_before_a_colon_is_written(self, tmp_path):
        definition = {"type": "StaticPartitionsDefinition", "partition_keys": ["A:2024"]}
        self._split(tmp_path, definition).handle_output(_output_context("split"), {"A:2024": _frame(1)})
        assert (tmp_path / "parts" / "A:2024.csv").is_file()

    def test_key_with_a_sub_folder_is_written(self, tmp_path):
        dynamic = {"type": "DynamicPartitionsDefinition", "name": "files"}
        self._split(tmp_path, dynamic).handle_output(_output_context("split"), {"2024/f1": _frame(1)})
        assert (tmp_path / "parts" / "2024" / "f1.csv").is_file()

    def test_dynamic_key_without_an_instance_is_written_and_not_registered(self, tmp_path, mocker):
        dynamic = {"type": "DynamicPartitionsDefinition", "name": "files"}
        register = mocker.spy(dg.DagsterInstance, "add_dynamic_partitions")
        context = _output_context("split")
        warning = mocker.patch.object(context.log, "warning")
        self._split(tmp_path, dynamic).handle_output(context, {"f1": _frame(1)})
        assert (tmp_path / "parts" / "f1.csv").is_file()
        register.assert_not_called()
        warning.assert_called_once_with("No Dagster instance: the keys written to 'parts' are not registered.")


def test_keyed_run_of_a_dynamic_key_outside_the_dataset_path_fails(tmp_path, instance):
    """A dynamic key added through the Dagster UI or API cannot read or write outside the dataset path."""
    dynamic = {"type": "DynamicPartitionsDefinition", "name": "files"}
    datasets = {"raw": _partitioned(tmp_path / "raw", dynamic), "cleaned": _partitioned(tmp_path / "cleaned", dynamic)}
    manager, _ = _translate([node(_identity, "raw", "cleaned", name="clean")], datasets)
    instance.add_dynamic_partitions("files", ["../other"])
    with pytest.raises(ValueError, match="outside the dataset path"):
        manager("raw").load_input(_input_context("clean", "../other", instance=instance))
    with pytest.raises(ValueError, match="outside the dataset path"):
        manager("cleaned").handle_output(_output_context("clean", "../other"), {"../other": _frame(1)})
    assert not (tmp_path / "other.csv").exists()


class TestOpsThatAreNotKedroNodes:
    """A hand-written op reads and writes the keys that Dagster resolves from its own asset."""

    CLEANED = dg.AssetKey(["base", "cleaned"])
    DAILY_DEF = dg.DailyPartitionsDefinition(start_date="2024-06-01")

    def _run(self, tmp_path, instance, asset, days=("04", "05"), dataset=None, raw_definition=DAILY, **kwargs):
        """Materialize a hand-written asset next to the asset of `cleaned`, daily by default."""
        cleaned = dataset or _partitioned(tmp_path / "cleaned", DAILY)
        cleaned.save_partitions({f"2024-06-{day}": _frame(int(day)) for day in days})
        manager, _ = _translate(
            [node(_identity, "raw", "cleaned", name="clean")],
            {"raw": _partitioned(tmp_path / "raw", raw_definition), "cleaned": cleaned},
        )
        definition = cleaned._get_partitions_definition()
        spec = dg.AssetSpec(self.CLEANED, partitions_def=definition).with_io_manager_key("cleaned_io_manager")
        return dg.materialize(
            [asset, spec],
            selection=[asset],
            resources={"cleaned_io_manager": manager("cleaned")},
            instance=instance,
            raise_on_error=False,
            **kwargs,
        )

    def _reader(self, partitions_def=None, mapping=None):
        """Return an asset that reads `cleaned` and the list of the keys that it received."""
        received = []

        @dg.asset(
            name="reader",
            partitions_def=partitions_def,
            ins={"cleaned": dg.AssetIn(key=self.CLEANED, partition_mapping=mapping)},
        )
        def reader(cleaned) -> None:
            received.extend(cleaned)

        return reader, received

    @staticmethod
    def _message(result):
        (failure,) = [event for event in result.all_events if event.is_step_failure]
        error = failure.step_failure_data.error
        while error.cause is not None:
            error = error.cause
        return error.message

    def test_daily_asset_reads_the_key_of_the_run(self, tmp_path, instance):
        reader, received = self._reader(self.DAILY_DEF)
        assert self._run(tmp_path, instance, reader, partition_key="2024-06-05").success
        assert received == ["2024-06-05"]

    def test_weekly_asset_follows_the_mapping_of_its_asset_in(self, tmp_path, instance):
        """The mapping selects the previous week, which the default mapping does not."""
        weekly = dg.WeeklyPartitionsDefinition(start_date="2024-06-02")
        reader, received = self._reader(weekly, dg.TimeWindowPartitionMapping(start_offset=-1, end_offset=-1))
        days = [f"{day:02}" for day in range(1, 17)]
        assert self._run(tmp_path, instance, reader, days, partition_key="2024-06-09").success
        assert received == [f"2024-06-{day:02}" for day in range(2, 9)]

    def test_range_run_reads_the_keys_of_the_range(self, tmp_path, instance):
        reader, received = self._reader(self.DAILY_DEF)
        tags = {
            "dagster/asset_partition_range_start": "2024-06-04",
            "dagster/asset_partition_range_end": "2024-06-05",
        }
        assert self._run(tmp_path, instance, reader, ["03", "04", "05", "06"], tags=tags).success
        assert received == ["2024-06-04", "2024-06-05"]

    @pytest.mark.parametrize("allow_missing", [False, True])
    def test_missing_partition(self, tmp_path, instance, allow_missing):
        reader, received = self._reader(self.DAILY_DEF)
        cleaned = _partitioned(tmp_path / "cleaned", DAILY, allow_missing_partitions=allow_missing)
        result = self._run(tmp_path, instance, reader, ["04"], cleaned, partition_key="2024-06-05")
        assert result.success is allow_missing
        assert received == []
        if not allow_missing:
            for text in ("'reader'", "'cleaned'", "are missing: '2024-06-05'"):
                assert text in self._message(result)

    @pytest.mark.parametrize("allow_missing", [False, True])
    def test_static_mapping_that_selects_no_key(self, tmp_path, instance, allow_missing):
        static = dg.StaticPartitionsDefinition(["p1", "p2"])
        reader, received = self._reader(static, dg.StaticPartitionMapping({"p1": "p1"}))
        cleaned = _partitioned(tmp_path / "cleaned", STATIC, allow_missing_partitions=allow_missing)
        raw = _partitioned(tmp_path / "raw", STATIC)
        manager, _ = _translate([node(_identity, "raw", "cleaned", name="clean")], {"raw": raw, "cleaned": cleaned})
        spec = dg.AssetSpec(self.CLEANED, partitions_def=static).with_io_manager_key("cleaned_io_manager")
        result = dg.materialize(
            [reader, spec],
            selection=[reader],
            resources={"cleaned_io_manager": manager("cleaned")},
            instance=instance,
            raise_on_error=False,
            partition_key="p2",
        )
        assert result.success is allow_missing
        assert received == []
        if not allow_missing:
            assert "Op 'reader' reads no partition of 'cleaned'" in self._message(result)

    def test_static_keys_are_read_in_the_order_of_the_definition(self, tmp_path, instance):
        """Dagster returns the keys of a static definition as a set, whose order changes between processes."""
        names = ["delta", "alpha", "echo", "bravo", "charlie"]
        definition = {"type": "StaticPartitionsDefinition", "partition_keys": names}
        cleaned = _partitioned(tmp_path / "cleaned", definition)
        cleaned.save_partitions({name: _frame(1) for name in names})
        raw = _partitioned(tmp_path / "raw", definition)
        manager, _ = _translate([node(_identity, "raw", "cleaned", name="clean")], {"raw": raw, "cleaned": cleaned})
        reader, received = self._reader(
            dg.StaticPartitionsDefinition(["one"]), dg.StaticPartitionMapping(dict.fromkeys(names, "one"))
        )
        spec = dg.AssetSpec(self.CLEANED, partitions_def=cleaned._get_partitions_definition())
        assert dg.materialize(
            [reader, spec.with_io_manager_key("cleaned_io_manager")],
            selection=[reader],
            resources={"cleaned_io_manager": manager("cleaned")},
            instance=instance,
            partition_key="one",
        ).success
        assert received == names

    def test_unpartitioned_asset_reads_every_stored_partition(self, tmp_path, instance):
        reader, received = self._reader()
        assert self._run(tmp_path, instance, reader).success
        assert received == ["2024-06-04", "2024-06-05"]

    def test_daily_asset_reads_every_partition_of_an_unpartitioned_asset(self, tmp_path, instance):
        """The asset of a dataset that a node writes in a run with no key has no partition definition."""
        cleaned = _partitioned(tmp_path / "cleaned", DAILY)
        cleaned.save_partitions({"2024-06-04": _frame(4), "2024-06-05": _frame(5)})
        manager, _ = _translate(
            [node(_identity, "archive", "cleaned", name="split")],
            {
                "archive": _Stored(),
                "cleaned": cleaned,
            },
        )
        reader, received = self._reader(self.DAILY_DEF)
        assert dg.materialize(
            [reader, dg.AssetSpec(self.CLEANED).with_io_manager_key("cleaned_io_manager")],
            selection=[reader],
            resources={"cleaned_io_manager": manager("cleaned")},
            instance=instance,
            partition_key="2024-06-05",
        ).success
        assert received == ["2024-06-04", "2024-06-05"]

    def test_dynamic_key_outside_the_dataset_path_fails(self, tmp_path, instance):
        definition = {"type": "DynamicPartitionsDefinition", "name": "files"}
        # With missing partitions allowed, only the path check can fail the read.
        cleaned = _partitioned(tmp_path / "cleaned", definition, allow_missing_partitions=True)
        instance.add_dynamic_partitions("files", ["f1", "../other"])
        reader, received = self._reader(dg.DynamicPartitionsDefinition(name="files"))
        result = self._run(tmp_path, instance, reader, [], cleaned, raw_definition=definition, partition_key="../other")
        assert not result.success
        assert "outside the dataset path" in self._message(result)
        assert received == []

    def test_op_of_a_partitioned_job_reads_every_stored_partition(self, tmp_path, instance):
        """An op that belongs to no asset has no mapping, also in a run with a key.

        Dagster resolves keys for the partitioned source asset that the op reads.
        """
        cleaned = _partitioned(tmp_path / "cleaned", DAILY)
        cleaned.save_partitions({"2024-06-04": _frame(4), "2024-06-05": _frame(5)})
        datasets = {"raw": _partitioned(tmp_path / "raw", DAILY), "cleaned": cleaned}
        manager, _ = _translate([node(_identity, "raw", "cleaned", name="clean")], datasets)
        received = []

        source = dg.AssetSpec(self.CLEANED, partitions_def=self.DAILY_DEF).with_io_manager_key("cleaned_io_manager")

        @dg.op
        def read_cleaned(cleaned):
            received.extend(cleaned)

        @dg.job(partitions_def=self.DAILY_DEF)
        def read_job():
            read_cleaned(source)

        defs = dg.Definitions(assets=[source], jobs=[read_job], resources={"cleaned_io_manager": manager("cleaned")})
        job = defs.get_repository_def().get_job("read_job")
        assert job.execute_in_process(instance=instance, partition_key="2024-06-05").success
        assert received == ["2024-06-04", "2024-06-05"]

    def _writer(self, keys, partitions_def):
        @dg.asset(key=self.CLEANED, partitions_def=partitions_def, io_manager_key="cleaned_io_manager")
        def writer():
            return {key: _frame(1) for key in keys}

        return writer

    def _write(self, tmp_path, instance, keys, partitions_def, **kwargs):
        datasets = {"raw": _partitioned(tmp_path / "raw", DAILY), "cleaned": _partitioned(tmp_path / "cleaned", DAILY)}
        manager, _ = _translate([node(_identity, "raw", "cleaned", name="clean")], datasets)
        return dg.materialize(
            [self._writer(keys, partitions_def)],
            resources={"cleaned_io_manager": manager("cleaned")},
            instance=instance,
            raise_on_error=False,
            **kwargs,
        )

    def test_daily_asset_writes_the_key_of_the_run(self, tmp_path, instance):
        result = self._write(tmp_path, instance, ["2024-06-05"], self.DAILY_DEF, partition_key="2024-06-05")
        assert result.success
        assert [path.name for path in (tmp_path / "cleaned").iterdir()] == ["2024-06-05.csv"]
        (event,) = result.get_asset_materialization_events()
        assert event.partition == "2024-06-05"
        assert "written_keys" not in event.materialization.metadata

    def test_daily_asset_that_returns_another_key_writes_nothing(self, tmp_path, instance):
        result = self._write(tmp_path, instance, ["2024-06-04"], self.DAILY_DEF, partition_key="2024-06-05")
        assert not result.success
        for text in ("'cleaned'", "returned the keys '2024-06-04'", "the run for the key '2024-06-05'"):
            assert text in self._message(result)
        assert not (tmp_path / "cleaned").exists()

    def test_unpartitioned_asset_writes_every_returned_key(self, tmp_path, instance):
        keys = ["2024-06-04", "2024-06-05"]
        assert self._write(tmp_path, instance, keys, None).success
        assert sorted(path.stem for path in (tmp_path / "cleaned").iterdir()) == keys

    def test_asset_with_another_definition_cannot_write_a_key_outside_the_dataset_definition(self, tmp_path, instance):
        """The run key of the asset is not a key of the daily definition of the dataset."""
        result = self._write(tmp_path, instance, ["foo"], dg.StaticPartitionsDefinition(["foo"]), partition_key="foo")
        assert not result.success
        for text in ("Op 'base__cleaned'", "returned the keys 'foo'", "not keys of its partition definition"):
            assert text in self._message(result)
        assert not (tmp_path / "cleaned").exists()

    def test_unpartitioned_asset_cannot_write_a_key_outside_the_dataset_definition(self, tmp_path, instance):
        result = self._write(tmp_path, instance, ["2024-06-05", "foo"], None)
        assert not result.success
        assert "returned the keys 'foo'" in self._message(result)
        assert not (tmp_path / "cleaned").exists()


class TestMaterializations:
    """Task 4.7: a job run with a key records one materialization per key it covers, and a run
    with no key records one materialization with no key, which lists the written partitions of
    a partitioned dataset in its `written_keys` metadata.
    """

    def test_keyed_write_records_one_event_with_the_key(self, daily_chain):
        manager, _, _ = daily_chain
        context = _output_context("clean", "2024-06-05")
        manager("cleaned").handle_output(context, {"2024-06-05": _frame(5)})
        assert _events(context) == [("base/cleaned", "2024-06-05")]
        (event,) = context.get_logged_events()
        assert "written_keys" not in event.metadata

    def test_run_with_no_key_records_one_event_with_no_key_that_lists_the_written_keys(self, tmp_path):
        datasets = {"archive": _Stored(), "parts": _partitioned(tmp_path / "parts", STATIC)}
        manager, _ = _translate([node(_identity, "archive", "parts", name="split")], datasets)
        context = _output_context("split")
        manager("parts").handle_output(context, {"p1": _frame(1), "p2": _frame(2)})
        assert _events(context) == [("base/parts", None)]
        (event,) = context.get_logged_events()
        assert event.metadata["written_keys"] == dg.MetadataValue.json(["p1", "p2"])

    def test_writer_that_returns_no_key_lists_no_written_keys(self, tmp_path):
        datasets = {"archive": _Stored(), "parts": _partitioned(tmp_path / "parts", STATIC)}
        manager, _ = _translate([node(_identity, "archive", "parts", name="split")], datasets)
        context = _output_context("split")
        manager("parts").handle_output(context, {})
        (event,) = context.get_logged_events()
        assert (event.partition, event.metadata["written_keys"]) == (None, dg.MetadataValue.json([]))

    def test_unpartitioned_output_of_a_run_with_no_key_has_no_written_keys(self, tmp_path):
        datasets = {"parts": _partitioned(tmp_path / "parts", STATIC), "summary": _Stored()}
        manager, _ = _translate([node(_identity, "parts", "summary", name="summarize")], datasets)
        context = _output_context("summarize")
        manager("summary").handle_output(context, {"total": 3})
        (event,) = context.get_logged_events()
        assert event.partition is None
        assert "written_keys" not in event.metadata

    def test_asset_run_with_no_key_adds_the_written_keys_to_dagster_event(self, tmp_path):
        datasets = {"archive": _Stored(), "parts": _partitioned(tmp_path / "parts", STATIC)}
        manager, _ = _translate([node(_identity, "archive", "parts", name="split")], datasets)
        context = _output_context("split", asset_key=dg.AssetKey(["base", "parts"]))
        manager("parts").handle_output(context, {"p1": _frame(1), "p2": _frame(2)})
        assert context.get_logged_events() == []
        assert context.consume_logged_metadata() == {"written_keys": dg.MetadataValue.json(["p1", "p2"])}

    def test_tracking_dataset_that_links_nodes_records_no_event(self, tmp_path):
        raw = _partitioned(tmp_path / "raw", DAILY)
        datasets = {
            "raw": raw,
            "features": _partitioned(tmp_path / "features", DAILY),
            "model": MlflowModelTrackingDataset(),
        }
        manager, _ = _translate(
            [
                node(_identity, "raw", ["features", "model"], name="train"),
                node(_identity, "model", None, name="evaluate"),
            ],
            datasets,
        )
        context = _output_context("train", "2024-06-05")
        manager("model").handle_output(context, "a model")
        assert _events(context) == []

    def test_events_carry_the_mlflow_run_url(self, tmp_path, monkeypatch):
        metadata = {
            "mlflow_experiment_id": "1",
            "mlflow_run_id": "abc",
            "mlflow_tracking_uri": "http://localhost:5000",
            "mlflow_run_url": "http://localhost:5000/#/experiments/1/runs/abc",
        }
        monkeypatch.setattr("kedro_dagster.catalog.get_mlflow_run_metadata", lambda config: dict(metadata))
        raw = _partitioned(tmp_path / "raw", DAILY)
        datasets = {
            "raw": raw,
            "cleaned": _partitioned(tmp_path / "cleaned", DAILY),
            "table": _Stored(metadata={"run_scoped": True}),
        }
        manager, _ = _translate(
            [node(_identity, "raw", ["cleaned", "table"], name="clean")], datasets, mlflow_config=object()
        )
        for name, value in (("cleaned", {"2024-06-05": _frame(5)}), ("table", {"x": 1})):
            context = _output_context("clean", "2024-06-05")
            manager(name).handle_output(context, value)
            (event,) = context.get_logged_events()
            assert event.partition == "2024-06-05"
            assert event.metadata["mlflow_run_url"] == dg.MetadataValue.url(metadata["mlflow_run_url"])

    def test_event_of_a_run_with_no_key_carries_the_mlflow_run_url_and_the_written_keys(self, tmp_path, monkeypatch):
        url = "http://localhost:5000/#/experiments/1/runs/abc"
        metadata = {"mlflow_experiment_id": "1", "mlflow_run_id": "abc", "mlflow_run_url": url}
        monkeypatch.setattr("kedro_dagster.catalog.get_mlflow_run_metadata", lambda config: dict(metadata))
        datasets = {"archive": _Stored(), "parts": _partitioned(tmp_path / "parts", STATIC)}
        manager, _ = _translate([node(_identity, "archive", "parts", name="split")], datasets, mlflow_config=object())
        context = _output_context("split")
        manager("parts").handle_output(context, {"p1": _frame(1)})
        (event,) = context.get_logged_events()
        assert event.partition is None
        assert event.metadata["mlflow_run_url"] == dg.MetadataValue.url(url)
        assert event.metadata["written_keys"] == dg.MetadataValue.json(["p1"])


def test_keys_written_to_a_dynamic_definition_by_a_run_with_no_key_are_registered(tmp_path):
    """Task 4.8: a run with no key registers the dynamic keys it writes."""
    datasets = {
        "archive": _Stored(),
        "parts": _partitioned(tmp_path / "parts", {"type": "DynamicPartitionsDefinition", "name": "files"}),
    }
    manager, _ = _translate([node(_identity, "archive", "parts", name="split")], datasets)

    @dg.op(name="split", out=dg.Out(io_manager_key="parts_io_manager"))
    def split():
        return {"f1": _frame(1), "f2": _frame(2)}

    @dg.job(resource_defs={"parts_io_manager": manager("parts")})
    def split_job():
        split()

    instance = dg.DagsterInstance.ephemeral()
    assert split_job.execute_in_process(instance=instance).success
    assert sorted(instance.get_dynamic_partitions("files")) == ["f1", "f2"]
    # A second run that writes the same keys registers nothing new.
    assert split_job.execute_in_process(instance=instance).success
    assert sorted(instance.get_dynamic_partitions("files")) == ["f1", "f2"]


class TestUnpartitionedDatasetsInKeyedRuns:
    """Task 4.9: datasets that are not partitioned are loaded and saved whole."""

    def _project(self, tmp_path, table, lookup):
        datasets = {
            "raw": _partitioned(tmp_path / "raw", STATIC),
            "cleaned": _partitioned(tmp_path / "cleaned", STATIC),
            "table": table,
            "lookup": lookup,
        }
        manager, _ = _translate([node(_identity, ["raw", "lookup"], ["cleaned", "table"], name="clean")], datasets)
        return manager

    def test_dictionary_lookup_table_is_loaded_whole(self, tmp_path):
        manager = self._project(tmp_path, _Stored(metadata={"run_scoped": True}), _Stored({"p1": 1, "zzz": 2}))
        assert manager("lookup").load_input(_input_context("clean", "p1")) == {"p1": 1, "zzz": 2}

    def test_dictionary_saved_to_a_run_scoped_dataset_is_saved_whole(self, tmp_path):
        table = _Stored(metadata={"run_scoped": True})
        manager = self._project(tmp_path, table, _Stored({}))
        context = _output_context("clean", "p1")
        manager("table").handle_output(context, {"x": 1, "y": 2})
        assert table.data == {"x": 1, "y": 2}
        assert _events(context) == [("base/table", "p1")]


def test_dataset_hooks_fire_with_the_node_in_a_keyed_run(daily_chain):
    """Task 4.10: the dataset hooks of a node op get the node."""
    manager, hook_manager, _ = daily_chain
    manager("raw").load_input(_input_context("clean", "2024-06-05"))
    manager("cleaned").handle_output(_output_context("clean", "2024-06-05"), {"2024-06-05": _frame(5)})

    loaded = hook_manager.hook.before_dataset_loaded.call_args.kwargs
    saved = hook_manager.hook.before_dataset_saved.call_args.kwargs
    assert (loaded["dataset_name"], loaded["node"].name) == ("raw", "clean")
    assert (saved["dataset_name"], saved["node"].name) == ("cleaned", "clean")


class TestKedroMemoryIOManager:
    """Task 10.1: the IO manager of in-memory values (design D15)."""

    def _manager(self, base_path=None, storage_options=None, instance=None):
        from kedro_dagster.catalog import kedro_memory_io_manager

        definition = kedro_memory_io_manager(base_path, storage_options)
        with dg.build_resources({"memory": definition}, instance=instance) as resources:
            return resources.memory

    @staticmethod
    def _output(run_id="run-1", **kwargs):
        return dg.build_output_context(run_id=run_id, step_key="clean", name="stats", **kwargs)

    def test_resource_list_shows_the_resource_name_as_its_type(self):
        from kedro_dagster.catalog import kedro_memory_io_manager

        assert kedro_memory_io_manager().resource_fn.__name__ == "kedro_memory_io_manager"

    def _roundtrip(self, manager, output, **input_kwargs):
        manager.handle_output(output, {"mean": 2.0})
        return manager.load_input(dg.build_input_context(name="stats", upstream_output=output, **input_kwargs))

    def test_run_with_a_key(self, tmp_path):
        manager = self._manager(str(tmp_path))
        assert self._roundtrip(manager, self._output(partition_key="2024-06-05"), partition_key="2024-06-05") == {
            "mean": 2.0
        }
        assert (tmp_path / "run-1" / "clean" / "stats.pickle").is_file()

    @pytest.mark.skipif(
        "asset_partitions_def" not in inspect.signature(dg.build_output_context).parameters,
        reason="build_output_context takes no range of keys before Dagster 1.11",
    )
    def test_range_run_ignores_the_range(self, tmp_path):
        manager = self._manager(str(tmp_path))
        keys = dg.PartitionKeyRange("2024-06-01", "2024-06-03")
        output = self._output(
            asset_partitions_def=dg.DailyPartitionsDefinition(start_date="2024-06-01"), asset_partition_key_range=keys
        )
        assert self._roundtrip(manager, output) == {"mean": 2.0}
        assert (tmp_path / "run-1" / "clean" / "stats.pickle").is_file()

    def test_run_with_no_key(self, tmp_path):
        manager = self._manager(str(tmp_path))
        assert self._roundtrip(manager, self._output()) == {"mean": 2.0}

    def test_reexecution_loads_from_the_run_that_produced_the_value(self, tmp_path):
        """The upstream output of a re-executed step names the earlier run, whose value is read."""
        manager = self._manager(str(tmp_path))
        manager.handle_output(self._output(run_id="first"), {"mean": 1.0})
        manager.handle_output(self._output(run_id="second"), {"mean": 3.0})
        loaded = manager.load_input(dg.build_input_context(name="stats", upstream_output=self._output(run_id="first")))
        assert loaded == {"mean": 1.0}

    def test_fsspec_memory_url(self):
        manager = self._manager("memory://kedro-dagster-test")
        assert self._roundtrip(manager, self._output(run_id="memory-run")) == {"mean": 2.0}

    def test_no_base_path_stores_under_the_instance_storage_folder(self, instance):
        manager = self._manager(instance=instance)
        manager.handle_output(self._output(), {"mean": 2.0})
        stored = Path(instance.storage_directory()) / "run-1" / "clean" / "stats.pickle"
        assert stored.is_file()

    def test_missing_value_names_the_dataset_the_path_and_the_setting(self, tmp_path):
        manager = self._manager(str(tmp_path))
        upstream = dg.build_output_context(run_id="run-1", step_key="clean", name="eu__stats")
        with pytest.raises(FileNotFoundError) as error:
            manager.load_input(dg.build_input_context(name="eu__stats", upstream_output=upstream))
        message = str(error.value)
        assert "'eu.stats'" in message
        assert str(tmp_path / "run-1" / "clean" / "eu__stats.pickle") in message
        assert "`memory_storage.base_path`" in message
        assert "every step of the run can reach" in message

    def test_missing_value_under_an_fsspec_url_shows_the_protocol(self):
        manager = self._manager("memory://kedro-dagster-missing")
        upstream = dg.build_output_context(run_id="run-1", step_key="clean", name="stats")
        with pytest.raises(FileNotFoundError) as error:
            manager.load_input(dg.build_input_context(name="stats", upstream_output=upstream))
        assert "'memory:///kedro-dagster-missing/run-1/clean/stats.pickle'" in str(error.value)

    def test_value_that_cannot_be_pickled_names_the_dataset_and_writes_no_file(self, tmp_path):
        import threading

        manager = self._manager(str(tmp_path))
        with pytest.raises(TypeError) as error:
            manager.handle_output(self._output(), threading.Lock())
        assert "'stats'" in str(error.value)
        assert "cannot be pickled" in str(error.value)
        assert not (tmp_path / "run-1").exists()

    def test_input_with_no_upstream_output(self, tmp_path):
        manager = self._manager(str(tmp_path))
        with pytest.raises(ValueError, match="no upstream output"):
            manager.load_input(dg.build_input_context(name="stats"))

    def test_no_base_path_and_no_instance(self):
        from kedro_dagster.catalog import kedro_memory_io_manager

        with pytest.raises(ValueError, match="`memory_storage.base_path`"):
            # `dg.build_init_resource_context` always gives an instance, so a stub stands for a context with none.
            kedro_memory_io_manager().resource_fn(SimpleNamespace(instance=None))

    def test_no_storage_options_open_the_storage_with_none(self, tmp_path, mocker):
        """The options of a credentials entry are checked at load time, in tests/test_memory_storage.py."""
        import fsspec.core

        spy = mocker.spy(fsspec.core, "url_to_fs")
        self._manager(str(tmp_path))
        assert spy.call_args.kwargs == {}
