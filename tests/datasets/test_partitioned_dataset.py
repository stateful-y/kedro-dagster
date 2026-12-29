# mypy: ignore-errors

from __future__ import annotations

import datetime
from pathlib import Path

import dagster as dg
import pandas as pd
import pytest
from fsspec.implementations.local import LocalFileSystem
from kedro.io import AbstractDataset
from kedro.io.catalog_config_resolver import CatalogConfigResolver
from kedro.io.core import DatasetError
from tests.scenarios.storage import CountingFilesystem

from kedro_dagster.datasets.partitioned_dataset import (
    DagsterPartitionedDataset,
    parse_dagster_definition,
)
from kedro_dagster.utils import get_partition_mapping

HOURLY_FMT = "%Y-%m-%d-%H%M"


def _make_static_dataset(tmp_path: Path, filename_suffix: str = "") -> DagsterPartitionedDataset:
    base = tmp_path / "data" / "03_primary" / "intermediate"
    base.mkdir(parents=True, exist_ok=True)
    # Create candidate files for p1, p2
    if filename_suffix:
        (base / f"p1{filename_suffix}").write_text("one")
        (base / f"p2{filename_suffix}").write_text("two")
    else:
        (base / "p1").write_text("one")
        (base / "p2").write_text("two")

    return DagsterPartitionedDataset(
        path=str(base),
        dataset={"type": "pandas.CSVDataset"},
        partition={"type": "StaticPartitionsDefinition", "partition_keys": ["p1", "p2"]},
        filename_suffix=filename_suffix,
    )


def test_definintion_parsing_with_string_and_class():
    """parse_dagster_definition accepts dotted class path or class object and returns config."""
    cls, cfg = parse_dagster_definition({"type": "StaticPartitionsDefinition", "partition_keys": ["a"]})
    assert cls is dg.StaticPartitionsDefinition
    assert cfg == {"partition_keys": ["a"]}

    cls2, cfg2 = parse_dagster_definition({"type": dg.IdentityPartitionMapping, "foo": 1})
    assert cls2 is dg.IdentityPartitionMapping
    assert cfg2 == {"foo": 1}


def test_definition_parsing_invalid_raises():
    """Invalid type path (relative/ends with dot) should raise TypeError."""
    with pytest.raises(TypeError):
        parse_dagster_definition({"type": ".StaticPartitionsDefinition"})


def test_definition_parsing_invalid_raises_with_message():
    """Error message explains that relative paths or trailing dots are not supported."""
    with pytest.raises(TypeError) as exc:
        parse_dagster_definition({"type": ".StaticPartitionsDefinition"})
    assert "does not support relative paths or paths ending with a dot" in str(exc.value)


class TestDagsterPartitionedDataset:
    def test_validate_partition_type_missing_key(self):
        """A partition definition with no `type` key triggers ValueError."""
        dataset = DagsterPartitionedDataset(
            path="in-memory",
            dataset={"type": "pandas.CSVDataset"},
            partition={"type": "StaticPartitionsDefinition", "partition_keys": ["p1"]},
        )
        with pytest.raises(ValueError):
            dataset._validate_partitions_definition({})

    def test_get_partitions_definition_and_keys(self, tmp_path: Path):
        """Instantiate partitions definition and enumerate its keys."""
        dataset = _make_static_dataset(tmp_path)
        partitions_def = dataset._get_partitions_definition()
        assert isinstance(partitions_def, dg.StaticPartitionsDefinition)
        assert set(partitions_def.get_partition_keys()) == {"p1", "p2"}

    def test_partition_mappings_instantiation(self):
        """Instantiate partition mapping objects from configuration."""
        dataset = DagsterPartitionedDataset(
            path="memory",
            dataset={"type": "pandas.CSVDataset"},
            partition={"type": "StaticPartitionsDefinition", "partition_keys": ["a"]},
            partition_mapping={"downstream": {"type": "IdentityPartitionMapping"}},
        )
        mappings = dataset._get_partition_mappings()
        assert isinstance(mappings, dict)
        assert list(mappings) == ["downstream"]
        assert isinstance(mappings["downstream"], dg.IdentityPartitionMapping)

    def test_describe_and_repr_include_partition_info(self, tmp_path: Path):
        """_describe and __repr__ include partition type and configuration details."""
        dataset = _make_static_dataset(tmp_path)
        description = dataset._describe()
        assert description["partition_type"] == "StaticPartitionsDefinition"
        assert description["partition_config"] == {"partition_keys": ["p1", "p2"]}
        representation = repr(dataset)
        assert "partition" in representation and "dataset" in representation

    def test_exists_true_when_partitions_are_stored(self, tmp_path: Path):
        """exists() returns True when partition files are present at the path."""
        dataset = _make_static_dataset(tmp_path)
        assert dataset._exists() is True

    def test_exists_false_when_no_partitions(self, tmp_path: Path):
        """exists() returns False when no partition files are present under the path."""
        empty_base = tmp_path / "data" / "03_primary" / "empty"
        empty_base.mkdir(parents=True, exist_ok=True)
        dataset = DagsterPartitionedDataset(
            path=str(empty_base),
            dataset={"type": "pandas.CSVDataset"},
            partition={"type": "StaticPartitionsDefinition", "partition_keys": ["a", "b"]},
        )
        assert dataset._exists() is False

    def test_get_partitions_definition_instantiation_error_message(self):
        """A definition that cannot be instantiated yields an error that names it and its config."""
        dataset = DagsterPartitionedDataset(
            path="memory",
            dataset={"type": "pandas.CSVDataset"},
            partition={"type": "DailyPartitionsDefinition"},
        )
        with pytest.raises(ValueError, match="Failed to instantiate partitions definition 'DailyPartitionsDefinition'"):
            dataset._get_partitions_definition()

    def test_partition_mappings_instantiation_error_message(self):
        """Invalid partition mapping configuration yields a helpful instantiation error."""
        dataset = DagsterPartitionedDataset(
            path="memory",
            dataset={"type": "pandas.CSVDataset"},
            partition={"type": "StaticPartitionsDefinition", "partition_keys": ["a"]},
            partition_mapping={"down": {"type": "IdentityPartitionMapping", "unknown": 1}},
        )
        with pytest.raises(ValueError) as exc:
            dataset._get_partition_mappings()
        assert (
            str(exc.value)
            == "Failed to instantiate partition mapping 'IdentityPartitionMapping' with config: {'unknown': 1}"
        )

    def test_save_non_dict_type_error_message(self, tmp_path: Path):
        """Saving a non-dict raises DatasetError and includes the inner validation message."""
        dataset = _make_static_dataset(tmp_path)
        with pytest.raises(DatasetError) as exc:
            dataset.save(["not", "a", "dict"])
        assert "Expected data to be a dict mapping partition keys to data, but got: <class 'list'>" in str(exc.value)


def _dataset(partition: dict, path: str = "data/parts", **kwargs) -> DagsterPartitionedDataset:
    return DagsterPartitionedDataset(path=path, dataset={"type": "pandas.CSVDataset"}, partition=partition, **kwargs)


class TestAcceptedDefinitions:
    """Task 2.1: static, time-window and dynamic definitions are accepted."""

    @pytest.mark.parametrize(
        ("partition", "expected_type"),
        [
            ({"type": "dagster.DailyPartitionsDefinition", "start_date": "2024-01-01"}, dg.DailyPartitionsDefinition),
            ({"type": "HourlyPartitionsDefinition", "start_date": "2020-01-01-00:00"}, dg.HourlyPartitionsDefinition),
            ({"type": "WeeklyPartitionsDefinition", "start_date": "2024-01-07"}, dg.WeeklyPartitionsDefinition),
            ({"type": "MonthlyPartitionsDefinition", "start_date": "2024-01-01"}, dg.MonthlyPartitionsDefinition),
            (
                {
                    "type": "TimeWindowPartitionsDefinition",
                    "start": "2024-01-01",
                    "cron_schedule": "0 0 * * *",
                    "fmt": "%Y-%m-%d",
                },
                dg.TimeWindowPartitionsDefinition,
            ),
            ({"type": "StaticPartitionsDefinition", "partition_keys": ["a"]}, dg.StaticPartitionsDefinition),
        ],
    )
    def test_definition_is_accepted(self, partition, expected_type):
        """The dataset loads and exposes a definition of the declared kind."""
        assert isinstance(_dataset(partition)._get_partitions_definition(), expected_type)

    def test_dynamic_definition_is_accepted(self):
        """A dynamic definition loads and keeps its name."""
        partitions_def = _dataset({
            "type": "dagster.DynamicPartitionsDefinition",
            "name": "files",
        })._get_partitions_definition()
        assert isinstance(partitions_def, dg.DynamicPartitionsDefinition)
        assert partitions_def.name == "files"

    def test_multi_dimensional_definition_is_rejected_with_the_dataset_name(self):
        """A multi-dimensional definition fails to load, and the error names the dataset and the supported kinds."""
        config = {
            "type": "kedro_dagster.DagsterPartitionedDataset",
            "path": "data/parts",
            "dataset": {"type": "pandas.CSVDataset"},
            "partition": {
                "type": "MultiPartitionsDefinition",
                "partitions_defs": {
                    "date": {"type": "StaticPartitionsDefinition", "partition_keys": ["2024-01"]},
                    "color": {"type": "StaticPartitionsDefinition", "partition_keys": ["red"]},
                },
            },
        }
        with pytest.raises(DatasetError) as exc:
            AbstractDataset.from_config("sales", config)
        message = str(exc.value)
        assert "'sales'" in message
        assert "MultiPartitionsDefinition" in message
        for kind in ("StaticPartitionsDefinition", "TimeWindowPartitionsDefinition", "DynamicPartitionsDefinition"):
            assert kind in message


class TestAcceptedMappings:
    """Task 2.2: identity, static and time-window mappings are accepted."""

    STATIC = {"type": "StaticPartitionsDefinition", "partition_keys": ["a", "b"]}
    DAILY = {"type": "DailyPartitionsDefinition", "start_date": "2024-01-01"}

    def test_identity_mapping(self):
        mappings = _dataset(self.STATIC, partition_mapping={"down": {"type": "IdentityPartitionMapping"}})
        assert isinstance(mappings._get_partition_mappings()["down"], dg.IdentityPartitionMapping)

    def test_static_mapping(self):
        mapping = {
            "type": "StaticPartitionMapping",
            "downstream_partition_keys_by_upstream_partition_key": {"a": "x", "b": "y"},
        }
        dataset = _dataset(self.STATIC, partition_mapping={"down": mapping})
        assert isinstance(dataset._get_partition_mappings()["down"], dg.StaticPartitionMapping)

    def test_time_window_mapping_with_offsets(self):
        """A time-window mapping keeps its offsets."""
        mapping = {"type": "dagster.TimeWindowPartitionMapping", "start_offset": -1, "end_offset": -1}
        built = _dataset(self.DAILY, partition_mapping={"features": mapping})._get_partition_mappings()["features"]
        assert isinstance(built, dg.TimeWindowPartitionMapping)
        assert (built.start_offset, built.end_offset) == (-1, -1)

    def test_mapping_keyed_by_a_dataset_pattern(self):
        """A mapping keyed by `{namespace}.cleaned` applies to reads by the node that writes `eu.cleaned`."""
        dataset = _dataset(self.DAILY, partition_mapping={"{namespace}.cleaned": {"type": "IdentityPartitionMapping"}})
        mappings = dataset._get_partition_mappings()
        resolver = CatalogConfigResolver(config={"{namespace}.cleaned": {"type": "pandas.CSVDataset", "filepath": "x"}})

        assert get_partition_mapping(mappings, ["eu.cleaned"], resolver) is mappings["{namespace}.cleaned"]

    def test_other_mapping_is_rejected_with_the_dataset_pair(self):
        """Another mapping type fails to load, and the error names the upstream and downstream datasets."""
        config = {
            "type": "kedro_dagster.DagsterPartitionedDataset",
            "path": "data/parts",
            "dataset": {"type": "pandas.CSVDataset"},
            "partition": self.STATIC,
            "partition_mapping": {"features": {"type": "dagster.LastPartitionMapping"}},
        }
        with pytest.raises(DatasetError) as exc:
            AbstractDataset.from_config("cleaned", config)
        message = str(exc.value)
        assert "'cleaned'" in message and "'features'" in message
        assert "LastPartitionMapping" in message


def _hourly_dataset(path: Path, **kwargs) -> DagsterPartitionedDataset:
    return DagsterPartitionedDataset(
        path=str(path),
        dataset={"type": "pandas.CSVDataset"},
        partition={"type": "HourlyPartitionsDefinition", "start_date": "2020-01-01-0000", "fmt": HOURLY_FMT},
        filename_suffix=".csv",
        **kwargs,
    )


class _ListingCacheFilesystem(LocalFileSystem):
    """Local filesystem that answers from cached listings and clears one folder at a time, as remote filesystems do."""

    def ls(self, path, detail=False, **kwargs):
        path = self._strip_protocol(path)
        if path not in self.dircache:
            self.dircache[path] = super().ls(path, detail=True, **kwargs)
        entries = self.dircache[path]
        return entries if detail else [entry["name"] for entry in entries]

    def exists(self, path, **kwargs):
        try:
            cached = self._ls_from_cache(self._strip_protocol(path))
        except FileNotFoundError:
            return False
        return bool(cached) or super().exists(path, **kwargs)

    def invalidate_cache(self, path=None):
        self.dircache.pop(path, None)


class TestPerKeyAccess:
    """Tasks 2.3 and 2.4: per-key loads, existence checks and writes."""

    def test_one_hourly_key_is_loaded_with_one_existence_check_and_no_listing(self, tmp_path, monkeypatch):
        """Loading one key of an hourly definition since 2020 lists nothing and checks one path."""
        dataset = _hourly_dataset(tmp_path)
        dataset.save_partitions({"2024-03-05-1300": pd.DataFrame({"x": [1]})})
        monkeypatch.setattr(
            dg.HourlyPartitionsDefinition,
            "get_partition_keys",
            lambda *args, **kwargs: pytest.fail("the keys of the definition were enumerated"),
        )
        counter = CountingFilesystem(dataset, monkeypatch)

        assert dataset.missing_partitions(["2024-03-05-1300"]) == []
        loaded = dataset.load_partitions(["2024-03-05-1300"])

        assert list(loaded) == ["2024-03-05-1300"]
        assert loaded["2024-03-05-1300"]().to_dict("list") == {"x": [1]}
        assert counter.calls == ["exists"]

    def test_custom_fmt_key_maps_to_its_file_name_and_is_listed_back(self, tmp_path):
        """A key of an hourly definition with a custom fmt is stored at `<path>/<key><suffix>` and load() finds it."""
        dataset = _hourly_dataset(tmp_path)
        dataset.save_partitions({"2024-03-05-1300": pd.DataFrame({"x": [1]})})

        assert (tmp_path / "2024-03-05-1300.csv").is_file()
        assert list(dataset.load()) == ["2024-03-05-1300"]

    def test_missing_partitions_returns_the_keys_that_are_not_stored(self, tmp_path):
        dataset = _make_static_dataset(tmp_path)
        assert dataset.missing_partitions(["p1", "p3", "p2"]) == ["p3"]

    def test_save_partitions_calls_lazy_values(self, tmp_path):
        """A callable value is called before it is saved when `save_lazily` is true."""
        dataset = _hourly_dataset(tmp_path)
        dataset.save_partitions({"2024-03-05-1300": lambda: pd.DataFrame({"x": [2]})})
        assert dataset.load_partitions(["2024-03-05-1300"])["2024-03-05-1300"]().to_dict("list") == {"x": [2]}

    def test_save_partitions_stores_a_callable_when_save_lazily_is_false(self, tmp_path):
        """A callable value is the data itself when `save_lazily` is false."""
        dataset = DagsterPartitionedDataset(
            path=str(tmp_path),
            dataset={"type": "pickle.PickleDataset"},
            partition={"type": "StaticPartitionsDefinition", "partition_keys": ["p1"]},
            save_lazily=False,
        )
        dataset.save_partitions({"p1": _make_static_dataset})
        assert dataset.load_partitions(["p1"])["p1"]() is _make_static_dataset

    @pytest.mark.parametrize("key", ["p2", "2024/p2"], ids=["flat", "sub-folder"])
    def test_missing_partitions_finds_a_partition_written_after_a_listing(self, tmp_path, monkeypatch, key):
        """A partition that another process wrote is not reported as missing from a cached listing."""
        dataset = _dataset(
            {"type": "DynamicPartitionsDefinition", "name": "files"}, path=str(tmp_path), filename_suffix=".csv"
        )
        filesystem = _ListingCacheFilesystem(skip_instance_cache=True)
        monkeypatch.setattr(DagsterPartitionedDataset, "_filesystem", filesystem)
        written = tmp_path / f"{key}.csv"
        written.parent.mkdir(exist_ok=True)
        (written.parent / "p1.csv").write_text("x")
        dataset.load()
        written.write_text("x")
        assert not filesystem.exists(written.as_posix())  # the cached listing does not hold it

        assert dataset.missing_partitions([key, "p3"]) == ["p3"]

    def test_save_partitions_keeps_other_partitions_when_overwrite_is_true(self, tmp_path):
        """Writing a second key with `overwrite: true` leaves the first partition in place."""
        dataset = _hourly_dataset(tmp_path, overwrite=True)
        dataset.save_partitions({"2024-03-05-1300": pd.DataFrame({"x": [1]})})
        dataset.save_partitions({"2024-03-05-1400": pd.DataFrame({"x": [2]})})

        assert sorted(path.name for path in tmp_path.iterdir()) == ["2024-03-05-1300.csv", "2024-03-05-1400.csv"]


class TestSaveWritesEveryKey:
    """save() writes every key it is given, as Kedro's PartitionedDataset does under `kedro run`."""

    def test_valid_static_key_is_saved(self, tmp_path):
        dataset = _make_static_dataset(tmp_path)
        dataset.save({"p1": pd.DataFrame({"x": [1]})})
        stored = pd.read_csv(tmp_path / "data" / "03_primary" / "intermediate" / "p1")
        assert stored.to_dict("list") == {"x": [1]}

    def test_key_outside_a_static_definition_is_saved(self, tmp_path):
        dataset = _make_static_dataset(tmp_path)
        dataset.save({"p9": pd.DataFrame({"x": [1]})})
        assert (tmp_path / "data" / "03_primary" / "intermediate" / "p9").is_file()

    def test_key_of_a_day_that_has_not_ended_is_saved(self, tmp_path):
        today = datetime.datetime.now(tz=datetime.UTC).strftime("%Y-%m-%d")
        dataset = _dataset({"type": "DailyPartitionsDefinition", "start_date": "2024-01-01"}, path=str(tmp_path))
        dataset.save({today: pd.DataFrame({"x": [1]})})
        assert (tmp_path / today).is_file()

    def test_data_that_is_not_a_dictionary_is_rejected(self, tmp_path):
        dataset = _make_static_dataset(tmp_path)
        with pytest.raises(DatasetError, match="Expected data to be a dict"):
            dataset.save(pd.DataFrame({"x": [1]}))


class TestAllowMissingPartitions:
    """Task 2.6: the `allow_missing_partitions` option."""

    def test_default_is_false(self):
        dataset = _dataset({"type": "StaticPartitionsDefinition", "partition_keys": ["a"]})
        assert dataset.allow_missing_partitions is False
        assert dataset._describe()["allow_missing_partitions"] is False

    def test_option_is_stored_and_described(self):
        dataset = _dataset(
            {"type": "StaticPartitionsDefinition", "partition_keys": ["a"]}, allow_missing_partitions=True
        )
        assert dataset.allow_missing_partitions is True
        assert dataset._describe()["allow_missing_partitions"] is True


def test_load_returns_every_stored_partition_of_a_daily_definition(tmp_path):
    """Task 2.7: load() returns every partition present in storage, as `kedro run` expects."""
    dataset = _dataset(
        {"type": "DailyPartitionsDefinition", "start_date": "2024-01-01"}, path=str(tmp_path), filename_suffix=".csv"
    )
    dataset.save({"2024-03-05": pd.DataFrame({"x": [1]}), "2024-03-06": pd.DataFrame({"x": [2]})})

    loaded = dataset.load()

    assert sorted(loaded) == ["2024-03-05", "2024-03-06"]
    assert loaded["2024-03-06"]().to_dict("list") == {"x": [2]}
