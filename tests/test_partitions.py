# mypy: ignore-errors

from __future__ import annotations

from datetime import UTC, datetime

import dagster as dg
import pytest
from kedro.io import AbstractDataset, DataCatalog, DatasetError
from kedro.pipeline import node, pipeline

from kedro_dagster._partitions import (
    group_nodes,
    plan_partitions,
    resolve_upstream_keys,
)
from kedro_dagster.constants import DEFAULT_PARTITION_PARAMS
from kedro_dagster.datasets import DagsterNothingDataset
from kedro_dagster.datasets.partitioned_dataset import DagsterPartitionedDataset
from kedro_dagster.utils import DAGSTER_VERSION, describe_partitions_definition

DAILY = {"type": "DailyPartitionsDefinition", "start_date": "2024-01-01"}
WEEKLY = {"type": "WeeklyPartitionsDefinition", "start_date": "2024-01-01"}
STATIC = {"type": "StaticPartitionsDefinition", "partition_keys": ["eu", "us"]}


def _identity(*args):
    return args[0] if args else None


def _partitioned(definition: dict, mapping: dict | None = None, **kwargs) -> DagsterPartitionedDataset:
    return DagsterPartitionedDataset(
        path="data/partitions",
        dataset={"type": "pandas.CSVDataset"},
        partition=definition,
        partition_mapping=mapping,
        **kwargs,
    )


class _Dataset(AbstractDataset):
    """Persisted dataset double that stores nothing."""

    def __init__(self, metadata: dict | None = None):
        self.metadata = metadata

    def _load(self):
        return None

    def _save(self, data) -> None:
        return None

    def _describe(self) -> dict:
        return {}


class CSVDataset(_Dataset):
    pass


class SQLTableDataset(_Dataset):
    pass


class MlflowCSVDataset(_Dataset):
    """Same class name as the artifact dataset kedro-mlflow builds around a CSV dataset."""


class MlflowModelTrackingDataset(_Dataset):
    pass


class MlflowMetricDataset(_Dataset):
    """Same class name and `run_id` behaviour as the kedro-mlflow metric dataset."""

    def __init__(self, run_id: str | None = None):
        super().__init__()
        self._run_id = run_id

    @property
    def run_id(self) -> str:
        return self._run_id or "id-of-the-open-mlflow-run"


def _catalog(**datasets) -> DataCatalog:
    return DataCatalog(datasets=datasets)


def _group(nodes, catalog, partition_params=DEFAULT_PARTITION_PARAMS, **kwargs):
    return group_nodes(pipeline(nodes), catalog, partition_params, **kwargs)


def _daily():
    return dg.DailyPartitionsDefinition(start_date="2024-01-01")


class TestNodesThatWritePartitionedData:
    def test_per_key_node(self):
        grouping = _group(
            [node(_identity, "raw", "cleaned", name="clean")],
            _catalog(raw=_partitioned(DAILY), cleaned=_partitioned(DAILY)),
        )
        assert grouping.groups == {"clean": _daily()}

    def test_producer_of_one_key(self):
        grouping = _group(
            [node(_identity, "params:partition_key", "raw", name="fetch")], _catalog(raw=_partitioned(DAILY))
        )
        assert grouping.groups == {"fetch": _daily()}

    def test_producer_that_declares_only_the_time_window(self):
        grouping = _group(
            [node(_identity, ["params:partition_start", "params:partition_end"], "raw", name="fetch")],
            _catalog(raw=_partitioned(DAILY)),
        )
        assert grouping.groups == {"fetch": _daily()}

    def test_producer_of_all_keys(self):
        grouping = _group(
            [node(_identity, "archive", "parts", name="split")],
            _catalog(archive=CSVDataset(), parts=_partitioned(STATIC)),
        )
        assert grouping.groups == {"split": None}

    def test_renamed_partition_parameter(self):
        grouping = _group(
            [node(_identity, "params:run_date", "raw", name="fetch")],
            _catalog(raw=_partitioned(DAILY)),
            partition_params=("run_date", "run_start", "run_end"),
        )
        assert grouping.groups == {"fetch": _daily()}


class TestNodesThatWriteNoPartitionedData:
    def test_collector(self):
        grouping = _group(
            [node(_identity, "weekly_agg", "summary", name="report")],
            _catalog(weekly_agg=_partitioned(WEEKLY), summary=CSVDataset()),
        )
        assert grouping.groups == {"report": None}

    def test_per_key_sink(self):
        grouping = _group(
            [node(_identity, ["cleaned", "params:partition_key"], None, name="append_to_db")],
            _catalog(cleaned=_partitioned(DAILY)),
        )
        assert grouping.groups == {"append_to_db": _daily()}

    def test_per_key_sink_that_reads_two_definitions(self):
        with pytest.raises(ValueError) as error:
            _group(
                [node(_identity, ["daily", "weekly", "params:partition_key"], None, name="mixed_sink")],
                _catalog(daily=_partitioned(DAILY), weekly=_partitioned(WEEKLY)),
            )
        message = str(error.value)
        assert "'mixed_sink'" in message
        assert "'daily'" in message
        assert "'weekly'" in message


class TestOrdinaryPartitionParameter:
    def test_parameter_with_no_partitioned_dataset_in_reach(self):
        grouping = _group([node(_identity, "params:partition_key", "raw", name="fetch")], _catalog(raw=CSVDataset()))
        assert grouping.groups == {"fetch": None}
        assert "'fetch'" in grouping.warnings["fetch"]
        assert "partition_params" in grouping.warnings["fetch"]

    def test_no_warning_for_a_keyed_node(self):
        grouping = _group(
            [node(_identity, "params:partition_key", "raw", name="fetch")], _catalog(raw=_partitioned(DAILY))
        )
        assert grouping.warnings == {}

    def test_no_warning_for_a_rejected_node_that_is_not_checked(self):
        grouping = _group(
            [node(_identity, "params:partition_key", ["daily", "weekly"], name="fetch")],
            _catalog(daily=_partitioned(DAILY), weekly=_partitioned(WEEKLY)),
            checked_nodes=[],
        )
        assert grouping.warnings == {}


class TestLinkedNodes:
    def test_in_memory_step_inside_a_per_key_chain(self):
        grouping = _group(
            [
                node(_identity, "raw", ["cleaned", "stats"], name="clean"),
                node(_identity, "stats", None, name="log_stats"),
            ],
            _catalog(raw=_partitioned(DAILY), cleaned=_partitioned(DAILY)),
        )
        assert grouping.groups == {"clean": _daily(), "log_stats": _daily()}
        assert grouping.linked_sets == (frozenset({"clean", "log_stats"}),)

    def test_node_that_reads_a_tracked_model(self):
        grouping = _group(
            [
                node(_identity, "raw", ["features", "model"], name="train"),
                node(_identity, "model", None, name="evaluate"),
            ],
            _catalog(raw=_partitioned(DAILY), features=_partitioned(DAILY), model=MlflowModelTrackingDataset()),
        )
        assert grouping.groups["evaluate"] == _daily()
        assert frozenset({"train", "evaluate"}) in grouping.linked_sets

    def test_marker_written_by_a_per_key_node(self):
        grouping = _group(
            [
                node(_identity, ["cleaned", "params:partition_key"], "report_sent", name="send"),
                node(_identity, "report_sent", None, name="archive"),
            ],
            _catalog(cleaned=_partitioned(DAILY), report_sent=DagsterNothingDataset()),
        )
        assert grouping.groups == {"send": _daily(), "archive": None}
        assert len(grouping.linked_sets) == 2

    def test_linked_nodes_with_two_definitions(self):
        with pytest.raises(ValueError) as error:
            _group(
                [
                    node(_identity, "raw", ["cleaned", "m"], name="clean"),
                    node(_identity, ["m", "cleaned"], "weekly_agg", name="agg"),
                ],
                _catalog(raw=_partitioned(DAILY), cleaned=_partitioned(DAILY), weekly_agg=_partitioned(WEEKLY)),
            )
        message = str(error.value)
        assert "'clean'" in message
        assert "'agg'" in message
        assert "'m'" in message

    def test_two_definitions_linked_through_a_third_node(self):
        with pytest.raises(ValueError) as error:
            _group(
                [
                    node(_identity, "raw", ["cleaned", "m1"], name="clean"),
                    node(_identity, "m1", "m2", name="mid"),
                    node(_identity, ["m2", "cleaned"], "weekly_agg", name="agg"),
                ],
                _catalog(raw=_partitioned(DAILY), cleaned=_partitioned(DAILY), weekly_agg=_partitioned(WEEKLY)),
            )
        message = str(error.value)
        for name in ("'clean'", "'agg'", "'m1'", "'m2'"):
            assert name in message

    def test_writer_of_all_keys_linked_to_a_per_key_node(self):
        with pytest.raises(ValueError) as error:
            _group(
                [
                    node(_identity, "archive", ["parts", "m"], name="split"),
                    node(_identity, ["parts", "m"], "cleaned", name="clean"),
                ],
                _catalog(archive=CSVDataset(), parts=_partitioned(DAILY), cleaned=_partitioned(DAILY)),
            )
        message = str(error.value)
        for name in ("'split'", "'parts'", "'m'"):
            assert name in message

    def test_error_in_a_set_that_is_not_checked_is_not_raised(self):
        grouping = _group(
            [
                node(_identity, "raw", ["cleaned", "m"], name="clean"),
                node(_identity, ["m", "cleaned"], "weekly_agg", name="agg"),
                node(_identity, "archive", "summary", name="other"),
            ],
            _catalog(
                raw=_partitioned(DAILY),
                cleaned=_partitioned(DAILY),
                weekly_agg=_partitioned(WEEKLY),
                archive=CSVDataset(),
                summary=CSVDataset(),
            ),
            checked_nodes=["other"],
        )
        assert grouping.groups["other"] is None


class TestOutputsOfOneNode:
    def test_daily_and_weekly_outputs_on_one_node(self):
        with pytest.raises(ValueError) as error:
            _group(
                [node(_identity, "raw", ["a", "b"], name="both")],
                _catalog(raw=_partitioned(DAILY), a=_partitioned(DAILY), b=_partitioned(WEEKLY)),
            )
        message = str(error.value)
        for name in ("'both'", "'a'", "'b'", "Daily", "Weekly"):
            assert name in message

    def test_per_key_node_with_a_plain_file_output(self):
        with pytest.raises(ValueError) as error:
            _group(
                [node(_identity, "raw", ["cleaned", "totals"], name="clean")],
                _catalog(raw=_partitioned(DAILY), cleaned=_partitioned(DAILY), totals=CSVDataset()),
            )
        message = str(error.value)
        assert "'clean'" in message
        assert "'totals'" in message
        assert "metadata.run_scoped" in message
        assert "partition_params" not in message

    def test_per_key_node_with_an_in_memory_output(self):
        grouping = _group(
            [node(_identity, "raw", ["cleaned", "stats"], name="clean")],
            _catalog(raw=_partitioned(DAILY), cleaned=_partitioned(DAILY)),
        )
        assert grouping.groups == {"clean": _daily()}

    def test_collector_with_an_ordinary_parameter_named_partition_key(self):
        with pytest.raises(ValueError) as error:
            _group(
                [node(_identity, ["weekly_agg", "params:partition_key"], "summary", name="report")],
                _catalog(weekly_agg=_partitioned(WEEKLY), summary=CSVDataset()),
            )
        message = str(error.value)
        for text in ("'report'", "'summary'", "partition_params", "metadata.run_scoped"):
            assert text in message

    def test_parameter_on_a_linked_node_that_reads_no_partitioned_data(self):
        with pytest.raises(ValueError) as error:
            _group(
                [
                    node(_identity, "raw", ["cleaned", "m"], name="clean"),
                    node(_identity, ["m", "params:partition_key"], "export", name="write_csv"),
                ],
                _catalog(raw=_partitioned(DAILY), cleaned=_partitioned(DAILY), export=CSVDataset()),
            )
        message = str(error.value)
        for text in ("'write_csv'", "'export'", "metadata.run_scoped"):
            assert text in message
        assert "partition_params" not in message

    def test_marker_output_of_a_per_key_node_is_allowed(self):
        grouping = _group(
            [node(_identity, "raw", ["cleaned", "done"], name="clean")],
            _catalog(raw=_partitioned(DAILY), cleaned=_partitioned(DAILY), done=DagsterNothingDataset()),
        )
        assert grouping.groups == {"clean": _daily()}


class TestRunScopedOutputs:
    def _per_key(self, **outputs):
        return [node(_identity, "raw", ["cleaned", *outputs], name="train")], _catalog(
            raw=_partitioned(DAILY), cleaned=_partitioned(DAILY), **outputs
        )

    def test_one_model_per_region(self):
        nodes, catalog = self._per_key(model=MlflowModelTrackingDataset(), metrics=MlflowMetricDataset())
        assert _group(nodes, catalog).groups == {"train": _daily()}

    def test_metric_without_run_id_while_an_mlflow_run_is_open(self):
        metrics = MlflowMetricDataset()
        assert metrics.run_id == "id-of-the-open-mlflow-run"
        nodes, catalog = self._per_key(metrics=metrics)
        assert _group(nodes, catalog).groups == {"train": _daily()}

    def test_tracking_dataset_pinned_to_one_mlflow_run(self):
        nodes, catalog = self._per_key(metrics=MlflowMetricDataset(run_id="abc"))
        with pytest.raises(ValueError) as error:
            _group(nodes, catalog)
        message = str(error.value)
        for text in ("'train'", "'metrics'", "metadata.run_scoped"):
            assert text in message

    def test_mlflow_artifact_dataset_without_the_flag(self):
        nodes, catalog = self._per_key(report=MlflowCSVDataset())
        with pytest.raises(ValueError) as error:
            _group(nodes, catalog)
        message = str(error.value)
        for text in ("'train'", "'report'", "metadata.run_scoped"):
            assert text in message

    def test_flagged_output(self):
        nodes, catalog = self._per_key(table=SQLTableDataset(metadata={"run_scoped": True}))
        assert _group(nodes, catalog).groups == {"train": _daily()}

    def test_flagged_output_does_not_link_nodes(self):
        grouping = _group(
            [
                node(_identity, "raw", ["cleaned", "table"], name="train"),
                node(_identity, "table", None, name="read_table"),
            ],
            _catalog(
                raw=_partitioned(DAILY),
                cleaned=_partitioned(DAILY),
                table=SQLTableDataset(metadata={"run_scoped": True}),
            ),
        )
        assert grouping.groups["read_table"] is None


@pytest.mark.parametrize(
    ("definition", "expected"),
    [
        (None, "no key"),
        (dg.DailyPartitionsDefinition(start_date="2024-01-01"), "Daily, starting 2024-01-01 UTC"),
        (dg.StaticPartitionsDefinition(["eu", "us"]), "static 'eu', 'us'"),
        (dg.DynamicPartitionsDefinition(name="files"), "dynamic 'files'"),
    ],
)
def test_describe_partitions_definition(definition, expected):
    assert describe_partitions_definition(definition) == expected


NOW = datetime(2024, 6, 12, 12, 0, tzinfo=UTC)  # a Wednesday
WEEKENDS = ["0 0 * * 6", "0 0 * * 0"]
requires_exclusions = pytest.mark.skipif(DAGSTER_VERSION < (1, 11, 0), reason="Dagster 1.10 has no exclusions")


def _keys(downstream, upstream, mapping, keys, **kwargs):
    kwargs.setdefault("current_time", NOW)
    result = resolve_upstream_keys(downstream, upstream, mapping, keys, **kwargs)
    return list(result.expected), list(result.missing)


def _daily_def(**kwargs):
    return dg.DailyPartitionsDefinition(start_date=kwargs.pop("start_date", "2024-06-01"), **kwargs)


def _weekly_def(start_date="2024-06-02", **kwargs):
    return dg.WeeklyPartitionsDefinition(start_date=start_date, **kwargs)


class TestResolveUpstreamKeys:
    @pytest.mark.parametrize("mapping", [None, dg.IdentityPartitionMapping()], ids=["default", "identity"])
    def test_same_key(self, mapping):
        assert _keys(_daily_def(), _daily_def(), mapping, ["2024-06-05"]) == (["2024-06-05"], [])

    def test_renamed_static_key(self):
        mapping = dg.StaticPartitionMapping({"1.csv": "10.csv", "2.csv": "20.csv"})
        upstream = dg.StaticPartitionsDefinition(["1.csv", "2.csv"])
        downstream = dg.StaticPartitionsDefinition(["10.csv", "20.csv"])
        assert _keys(downstream, upstream, mapping, ["20.csv"]) == (["2.csv"], [])

    def test_seven_days_for_one_week(self):
        expected, missing = _keys(_weekly_def(), _daily_def(), None, ["2024-06-02"])
        assert expected == [f"2024-06-0{day}" for day in range(2, 9)]
        assert missing == []

    def test_offset_of_minus_one_day(self):
        mapping = dg.TimeWindowPartitionMapping(start_offset=-1, end_offset=-1)
        assert _keys(_daily_def(), _daily_def(), mapping, ["2024-06-05"]) == (["2024-06-04"], [])

    def test_start_and_end_offsets_that_differ(self):
        mapping = dg.TimeWindowPartitionMapping(start_offset=-2, end_offset=0)
        expected = ["2024-06-03", "2024-06-04", "2024-06-05"]
        assert _keys(_daily_def(), _daily_def(), mapping, ["2024-06-05"]) == (expected, [])

    def test_first_key_with_an_offset_of_minus_one_day(self):
        mapping = dg.TimeWindowPartitionMapping(start_offset=-1, end_offset=-1)
        assert _keys(_daily_def(), _daily_def(), mapping, ["2024-06-01"]) == ([], [])

    def test_newest_key_of_an_open_ended_definition_with_an_offset_of_plus_one_day(self):
        mapping = dg.TimeWindowPartitionMapping(start_offset=1, end_offset=1)
        assert _keys(_daily_def(), _daily_def(), mapping, ["2024-06-11"]) == ([], ["2024-06-12"])

    def test_newest_key_of_a_definition_that_ends_in_the_future(self):
        mapping = dg.TimeWindowPartitionMapping(start_offset=1, end_offset=1)
        partitions_def = _daily_def(end_date="2024-07-01")
        assert _keys(partitions_def, partitions_def, mapping, ["2024-06-11"]) == ([], ["2024-06-12"])

    def test_last_key_of_a_definition_that_has_ended(self):
        mapping = dg.TimeWindowPartitionMapping(start_offset=1, end_offset=1)
        partitions_def = _daily_def(end_date="2024-06-05")
        assert _keys(partitions_def, partitions_def, mapping, ["2024-06-04"]) == ([], [])

    def test_weekly_key_with_offsets_of_minus_one_reads_the_previous_week(self):
        mapping = dg.TimeWindowPartitionMapping(start_offset=-1, end_offset=-1)
        expected, missing = _keys(_weekly_def(), _daily_def(), mapping, ["2024-06-09"])
        assert expected == [f"2024-06-0{day}" for day in range(2, 9)]
        assert missing == []

    def test_week_cut_by_the_start_date_of_a_daily_definition(self):
        assert _keys(_weekly_def("2024-05-26"), _daily_def(), None, ["2024-05-26"]) == (["2024-06-01"], [])

    def test_daily_key_whose_week_is_not_finished(self):
        assert _keys(_daily_def(), _weekly_def(), None, ["2024-06-11"]) == ([], ["2024-06-09"])

    def test_daily_key_in_a_week_cut_by_the_end_date_of_the_weekly_definition(self):
        upstream = _weekly_def(end_date="2024-06-12")
        assert _keys(_daily_def(), upstream, None, ["2024-06-11"]) == ([], [])

    def test_range_over_existing_days_and_one_unfinished_day(self):
        downstream = _daily_def(end_offset=1)
        expected, missing = _keys(downstream, _daily_def(), None, ["2024-06-10", "2024-06-11", "2024-06-12"])
        assert expected == ["2024-06-10", "2024-06-11"]
        assert missing == ["2024-06-12"]

    def test_upstream_definition_with_no_partition_yet(self):
        upstream = _daily_def(start_date="2024-06-12")
        assert _keys(_daily_def(), upstream, None, ["2024-06-11", "2024-06-12"]) == ([], ["2024-06-12"])

    @requires_exclusions
    def test_daily_key_on_a_saturday_reads_nothing_from_a_definition_without_weekends(self):
        assert _keys(_daily_def(), _daily_def(exclusions=WEEKENDS), None, ["2024-06-08"]) == ([], [])

    @requires_exclusions
    def test_hourly_key_on_a_saturday_does_not_read_friday(self):
        downstream = dg.HourlyPartitionsDefinition(start_date="2024-06-01-00:00")
        assert _keys(downstream, _daily_def(exclusions=WEEKENDS), None, ["2024-06-08-10:00"]) == ([], [])

    @requires_exclusions
    def test_job_without_weekends_reads_the_weekend_on_monday(self):
        mapping = dg.TimeWindowPartitionMapping(start_offset=-1, end_offset=-1)
        expected, missing = _keys(_daily_def(exclusions=WEEKENDS), _daily_def(), mapping, ["2024-06-10"])
        assert expected == ["2024-06-07", "2024-06-08", "2024-06-09"]
        assert missing == []

    @pytest.mark.parametrize("mapping", [None, dg.TimeWindowPartitionMapping()])
    def test_repeated_hour_at_the_end_of_daylight_saving_time(self, mapping):
        partitions_def = dg.HourlyPartitionsDefinition(start_date="2023-10-28-00:00", timezone="Europe/Paris")
        now = datetime(2023, 11, 1, tzinfo=UTC)
        keys = [key for key in partitions_def.get_partition_keys(current_time=now) if key.startswith("2023-10-29-02")]
        assert len(keys) == 2
        for key in keys:
            assert _keys(partitions_def, partitions_def, mapping, [key], current_time=now) == ([key], [])

    def test_definition_with_an_end_offset_of_one(self):
        partitions_def = _daily_def(end_offset=1)
        assert _keys(partitions_def, partitions_def, None, ["2024-06-12"]) == (["2024-06-12"], [])

    def test_identity_between_equal_static_definitions(self):
        partitions_def = dg.StaticPartitionsDefinition(["eu", "us"])
        assert _keys(partitions_def, dg.StaticPartitionsDefinition(["eu", "us"]), None, ["us"]) == (["us"], [])

    def test_identity_between_dynamic_definitions_lists_no_key(self, monkeypatch):
        instance = dg.DagsterInstance.ephemeral()
        instance.add_dynamic_partitions("files", ["a.csv"])

        def fail(*args, **kwargs):
            raise AssertionError("get_partition_keys was called")

        monkeypatch.setattr(dg.DynamicPartitionsDefinition, "get_partition_keys", fail)
        partitions_def = dg.DynamicPartitionsDefinition(name="files")
        result = _keys(partitions_def, partitions_def, None, ["a.csv", "b.csv"], instance=instance)
        assert result == (["a.csv"], ["b.csv"])

    def test_static_mapping_returns_the_keys_in_the_order_of_the_upstream_definition(self):
        upstream_keys = [f"u{(n * 7) % 20}" for n in range(20)]
        mapping = dg.StaticPartitionMapping(dict.fromkeys(sorted(upstream_keys), "d"))
        upstream_def = dg.StaticPartitionsDefinition(upstream_keys)
        assert _keys(dg.StaticPartitionsDefinition(["d"]), upstream_def, mapping, ["d"]) == (upstream_keys, [])

    def test_no_default_mapping(self):
        with pytest.raises(ValueError, match="No partition mapping applies"):
            _keys(dg.StaticPartitionsDefinition(["a"]), dg.StaticPartitionsDefinition(["b"]), None, ["a"])

    def test_mapping_that_does_not_fit_the_definitions(self):
        static = dg.StaticPartitionsDefinition(["a"])
        with pytest.raises(ValueError, match="TimeWindowPartitionMapping does not apply from static 'a'"):
            _keys(static, static, dg.TimeWindowPartitionMapping(), ["a"])


STATIC_AB = {"type": "StaticPartitionsDefinition", "partition_keys": ["a", "b"]}
STATIC_ABC = {"type": "StaticPartitionsDefinition", "partition_keys": ["a", "b", "c"]}
OFFSET = {"type": "TimeWindowPartitionMapping", "start_offset": -1, "end_offset": -1}
IDENTITY = {"type": "IdentityPartitionMapping"}


def _plan(nodes, catalog, jobs=None, translated=None, **kwargs):
    full = pipeline(nodes)
    names = [node.name for node in full.nodes]
    jobs = {"job": full} if jobs is None else jobs
    return plan_partitions(full, catalog, jobs, names if translated is None else translated, current_time=NOW, **kwargs)


def _plan_error(nodes, catalog, **kwargs) -> str:
    with pytest.raises(ValueError) as error:
        _plan(nodes, catalog, **kwargs)
    return str(error.value)


class TestPlanPartitions:
    def test_daily_chain(self):
        plan = _plan(
            [node(_identity, "raw", "cleaned", name="clean")],
            _catalog(raw=_partitioned(DAILY), cleaned=_partitioned(DAILY)),
        )
        assert plan.job_partitions == {"job": _daily()}
        assert plan.mappings == {("clean", "raw"): dg.IdentityPartitionMapping()}
        assert plan.dataset_assets["cleaned"].graph_name == "clean_set"
        assert plan.dataset_assets["cleaned"].partitions_def == _daily()

    def test_no_default_between_two_static_definitions(self):
        message = _plan_error(
            [node(_identity, "raw", "cleaned", name="clean")],
            _catalog(raw=_partitioned(STATIC_AB), cleaned=_partitioned(STATIC)),
        )
        for text in ("'clean'", "'raw'", "'cleaned'", "static 'eu', 'us'", "declare a mapping", "partition_mapping"):
            assert text in message

    def test_no_default_between_a_daily_input_and_a_static_output(self):
        message = _plan_error(
            [node(_identity, "raw", "cleaned", name="clean")],
            _catalog(raw=_partitioned(DAILY), cleaned=_partitioned(STATIC)),
        )
        for text in ("'clean'", "'raw'", "static 'eu', 'us'", "not supported", "collector"):
            assert text in message

    def test_node_with_no_partitioned_output_reads_another_static_definition(self):
        message = _plan_error(
            [
                node(_identity, "raw", ["cleaned", "m"], name="clean"),
                node(_identity, ["m", "other"], None, name="sink"),
            ],
            _catalog(raw=_partitioned(STATIC), cleaned=_partitioned(STATIC), other=_partitioned(STATIC_AB)),
        )
        for text in ("'sink'", "'other'", "static 'eu', 'us'", "no mapping can apply"):
            assert text in message
        assert "partition_mapping" not in message
        assert "'cleaned'" not in message

    def test_different_mappings_for_two_outputs_of_one_node(self):
        message = _plan_error(
            [node(_identity, "raw", ["a", "b"], name="both")],
            _catalog(raw=_partitioned(DAILY, {"a": OFFSET}), a=_partitioned(DAILY), b=_partitioned(DAILY)),
        )
        for text in ("'both'", "'raw'", "'a'", "'b'", "Daily", "different partition mappings"):
            assert text in message

    def test_two_nodes_of_one_set_read_one_dataset_with_two_mappings(self):
        message = _plan_error(
            [
                node(_identity, "raw", ["a", "m"], name="first"),
                node(_identity, ["m", "raw"], "b", name="second"),
            ],
            _catalog(
                raw=_partitioned(DAILY, {"a": IDENTITY, "b": OFFSET}), a=_partitioned(DAILY), b=_partitioned(DAILY)
            ),
        )
        daily = describe_partitions_definition(_daily())
        for text in (
            "Nodes 'first' and 'second' are built into one asset ('first_set')",
            f"runs per key of {daily}",
            f"read 'raw' ({daily})",
            "IdentityPartitionMapping for 'first', which writes 'a', and ",
            "start_offset=-1, end_offset=-1) for 'second', which writes 'b'. ",
        ):
            assert text in message

    def test_two_mappings_for_a_dataset_that_the_asset_writes(self):
        """The dataset is not an input of the asset, so each node keeps its own mapping."""
        plan = _plan(
            [
                node(_identity, "params:partition_key", ["raw", "m"], name="fetch"),
                node(_identity, ["raw", "m"], "a", name="first"),
                node(_identity, ["raw", "m"], "b", name="second"),
            ],
            _catalog(
                raw=_partitioned(DAILY, {"a": IDENTITY, "b": OFFSET}), a=_partitioned(DAILY), b=_partitioned(DAILY)
            ),
        )
        assert len(plan.assets) == 1
        assert plan.mappings == {
            ("first", "raw"): dg.IdentityPartitionMapping(),
            ("second", "raw"): dg.TimeWindowPartitionMapping(start_offset=-1, end_offset=-1),
        }

    def test_time_window_mapping_between_static_definitions(self):
        message = _plan_error(
            [node(_identity, "raw", "cleaned", name="clean")],
            _catalog(raw=_partitioned(STATIC_AB, {"cleaned": OFFSET}), cleaned=_partitioned(STATIC)),
        )
        for text in ("'clean'", "'raw'", "static 'eu', 'us'", "two time-window definitions"):
            assert text in message

    def test_time_window_mapping_across_two_time_zones(self):
        paris = {"type": "DailyPartitionsDefinition", "start_date": "2024-01-01", "timezone": "Europe/Paris"}
        message = _plan_error(
            [node(_identity, "raw", "weekly_agg", name="agg")],
            _catalog(raw=_partitioned(paris), weekly_agg=_partitioned(WEEKLY)),
        )
        for text in ("'agg'", "'raw'", "Weekly", "Europe/Paris", "UTC"):
            assert text in message

    @pytest.mark.parametrize(
        ("keys", "unknown"),
        [
            ({"a": "eu", "z": "us"}, "do not exist: 'z' in 'raw'."),
            ({"a": "eu", "b": ["us", "fr", "de"]}, "do not exist: 'de', 'fr' in the definition of 'clean'."),
            ({"a": "eu", "z": "fr"}, "do not exist: 'z' in 'raw', 'fr' in the definition of 'clean'."),
        ],
        ids=["upstream", "downstream", "both"],
    )
    def test_static_mapping_with_an_unknown_key(self, keys, unknown):
        mapping = {"type": "StaticPartitionMapping", "downstream_partition_keys_by_upstream_partition_key": keys}
        message = _plan_error(
            [node(_identity, "raw", "cleaned", name="clean")],
            _catalog(raw=_partitioned(STATIC_AB, {"cleaned": mapping}), cleaned=_partitioned(STATIC)),
        )
        for text in ("'clean'", "'raw'", "static 'eu', 'us'", unknown):
            assert text in message

    def test_static_mapping_between_two_daily_definitions(self):
        mapping = {
            "type": "StaticPartitionMapping",
            "downstream_partition_keys_by_upstream_partition_key": {"2024-01-01": "2024-01-02"},
        }
        message = _plan_error(
            [node(_identity, "raw", "cleaned", name="clean")],
            _catalog(raw=_partitioned(DAILY, {"cleaned": mapping}), cleaned=_partitioned(DAILY)),
        )
        for text in ("'clean'", "'raw'", "'cleaned'", "Daily", "StaticPartitionMapping, which needs two static"):
            assert text in message

    def test_identity_between_two_different_time_window_definitions(self):
        message = _plan_error(
            [node(_identity, "raw", "cleaned", name="clean")],
            _catalog(raw=_partitioned(DAILY, {"cleaned": IDENTITY}), cleaned=_partitioned(WEEKLY)),
        )
        for text in ("'clean'", "'raw'", "Weekly", "TimeWindowPartitionMapping"):
            assert text in message

    def test_identity_between_a_static_and_a_dynamic_definition(self):
        dynamic = {"type": "DynamicPartitionsDefinition", "name": "files"}
        message = _plan_error(
            [node(_identity, "raw", "cleaned", name="clean")],
            _catalog(raw=_partitioned(dynamic, {"cleaned": IDENTITY}), cleaned=_partitioned(STATIC)),
        )
        for text in ("'clean'", "'raw'", "IdentityPartitionMapping", "two definitions of the same kind"):
            assert text in message

    @pytest.mark.filterwarnings("ignore::dagster.BetaWarning")
    def test_time_window_mapping_that_allows_nonexistent_partitions(self):
        mapping = {**OFFSET, "allow_nonexistent_upstream_partitions": True}
        message = _plan_error(
            [node(_identity, "raw", "cleaned", name="clean")],
            _catalog(raw=_partitioned(DAILY, {"cleaned": mapping}), cleaned=_partitioned(DAILY)),
        )
        for text in ("'clean'", "'raw'", "Daily", "allow_missing_partitions"):
            assert text in message

    def test_static_key_that_selects_no_upstream_key(self):
        message = _plan_error(
            [node(_identity, "raw", "cleaned", name="clean")],
            _catalog(raw=_partitioned(STATIC_AB, {"cleaned": IDENTITY}), cleaned=_partitioned(STATIC_ABC)),
        )
        for text in ("'clean'", "'raw'", "static 'a', 'b', 'c'", "'c'", "allow_missing_partitions"):
            assert text in message

    def test_every_static_key_that_selects_no_upstream_key_is_named(self):
        message = _plan_error(
            [node(_identity, "raw", "cleaned", name="clean")],
            _catalog(
                raw=_partitioned({**STATIC_AB, "partition_keys": ["b"]}, {"cleaned": IDENTITY}),
                cleaned=_partitioned(STATIC_ABC),
            ),
        )
        assert "The keys 'a', 'c' select no key of 'raw'." in message

    def test_static_key_that_selects_no_upstream_key_with_missing_partitions_allowed(self):
        catalog = _catalog(
            raw=_partitioned(STATIC_AB, {"cleaned": IDENTITY}, allow_missing_partitions=True),
            cleaned=_partitioned(STATIC_ABC),
        )
        plan = _plan([node(_identity, "raw", "cleaned", name="clean")], catalog)
        assert plan.mappings == {("clean", "raw"): dg.IdentityPartitionMapping()}

    def test_mapping_error_in_a_set_that_is_not_translated(self):
        nodes = [
            node(_identity, "raw", "cleaned", name="clean"),
            node(_identity, "archive", "summary", name="report"),
        ]
        catalog = _catalog(
            raw=_partitioned(STATIC_AB), cleaned=_partitioned(STATIC), archive=CSVDataset(), summary=CSVDataset()
        )
        plan = _plan(nodes, catalog, jobs={}, translated=["report"])
        assert plan.mappings == {}
        assert plan.job_partitions == {}

    def test_graph_named_like_a_node(self):
        message = _plan_error(
            [
                node(_identity, "raw", "cleaned", name="clean"),
                node(_identity, "archive", "summary", name="clean_set"),
            ],
            _catalog(raw=_partitioned(DAILY), cleaned=_partitioned(DAILY), archive=CSVDataset(), summary=CSVDataset()),
            jobs={},
        )
        assert "'clean_set'" in message
        assert "'clean'" in message

    @pytest.mark.parametrize("dataset", ["eu__train_set", "eu.train_set"])
    def test_graph_named_like_a_dataset_that_no_translated_node_writes(self, dataset):
        catalog = _catalog(**{dataset: CSVDataset(), "model": CSVDataset()})
        message = _plan_error([node(_identity, dataset, "model", name="eu.train")], catalog)
        for text in ("'eu.train'", "graph named 'eu__train_set'", f"dataset '{dataset}'"):
            assert text in message

    def test_graph_named_like_a_dataset_that_a_pipeline_that_is_not_translated_writes(self):
        nodes = [
            node(_identity, "archive", "train_set", name="prepare"),
            node(_identity, "train_set", "model", name="train"),
        ]
        catalog = _catalog(archive=CSVDataset(), train_set=CSVDataset(), model=CSVDataset())
        message = _plan_error(nodes, catalog, jobs={}, translated=["train"])
        assert "dataset 'train_set'" in message

    def test_graph_named_like_a_dataset_that_a_translated_node_writes(self):
        """That dataset is an output of an asset, not a specification, so the names do not clash."""
        catalog = _catalog(raw=CSVDataset(), train_set=CSVDataset())
        plan = _plan([node(_identity, "raw", "train_set", name="train")], catalog)
        assert [asset.graph_name for asset in plan.assets] == ["train_set"]

    def test_set_with_no_asset_has_no_plan_and_no_name_check(self):
        nodes = [
            node(_identity, "notify_set", "m", name="notify"),
            node(_identity, "m", None, name="notify_set"),
        ]
        plan = _plan(nodes, _catalog(notify_set=CSVDataset()))
        assert plan.assets == ()

    def test_set_with_no_asset_keeps_its_mappings(self):
        plan = _plan(
            [node(_identity, ["raw", "params:partition_key"], None, name="send")], _catalog(raw=_partitioned(DAILY))
        )
        assert plan.assets == ()
        assert plan.mappings == {("send", "raw"): dg.IdentityPartitionMapping()}

    def test_sets_whose_assets_depend_on_each_other_are_merged(self):
        nodes = [
            node(_identity, "raw", ["model", "stats"], name="train"),
            node(_identity, "model", "predictions", name="predict"),
            node(_identity, ["stats", "predictions"], "report_out", name="report"),
        ]
        catalog = _catalog(raw=CSVDataset(), model=CSVDataset(), predictions=CSVDataset(), report_out=CSVDataset())
        plan = _plan(nodes, catalog, jobs={})
        assert len(plan.assets) == 1
        assert plan.assets[0].nodes == {"train", "predict", "report"}
        assert plan.assets[0].graph_name == "train_set"

    def test_merged_sets_in_different_groups(self):
        nodes = [
            node(_identity, "raw", ["model", "stats"], name="train"),
            node(_identity, ["model", "params:partition_key"], "predictions", name="predict"),
            node(_identity, ["stats", "predictions"], "report_out", name="report"),
        ]
        catalog = _catalog(
            raw=CSVDataset(), model=CSVDataset(), predictions=_partitioned(DAILY), report_out=CSVDataset()
        )
        message = _plan_error(nodes, catalog, jobs={})
        for text in ("'train'", "'report'", "'predict'", "'model'", "'predictions'", "Daily", "no key"):
            assert text in message

    def test_merged_sets_read_one_dataset_with_two_mappings(self):
        nodes = [
            node(_identity, "raw", ["model", "stats"], name="train"),
            node(_identity, ["model", "raw"], "predictions", name="predict"),
            node(_identity, ["stats", "predictions"], "report_out", name="report"),
        ]
        catalog = _catalog(
            raw=_partitioned(DAILY, {"model": IDENTITY, "predictions": OFFSET}),
            model=_partitioned(DAILY),
            predictions=_partitioned(DAILY),
            report_out=_partitioned(DAILY),
        )
        message = _plan_error(nodes, catalog, jobs={})
        for text in ("'train'", "'predict'", "'raw'", "IdentityPartitionMapping", "start_offset=-1"):
            assert text in message

    def test_job_that_holds_one_of_two_merged_sets(self):
        nodes = [
            node(_identity, "raw", ["model", "stats"], name="train"),
            node(_identity, "model", "predictions", name="predict"),
            node(_identity, ["stats", "predictions"], "report_out", name="report"),
        ]
        catalog = _catalog(raw=CSVDataset(), model=CSVDataset(), predictions=CSVDataset(), report_out=CSVDataset())
        plan = _plan(nodes, catalog, jobs={"predict_only": pipeline([nodes[1]])})
        assert plan.job_nodes == {"predict_only": frozenset({"predict"})}
        assert plan.assets[0].nodes == {"train", "predict", "report"}

    def test_job_that_spans_groups(self):
        nodes = [
            node(_identity, "raw", "cleaned", name="clean"),
            node(_identity, "cleaned", "weekly_agg", name="agg"),
            node(_identity, "weekly_agg", "summary", name="report"),
        ]
        catalog = _catalog(
            raw=_partitioned(DAILY),
            cleaned=_partitioned(DAILY),
            weekly_agg=_partitioned(WEEKLY, {"summary": IDENTITY}),
            summary=CSVDataset(),
        )
        message = _plan_error(nodes, catalog, jobs={"etl": pipeline(nodes)})
        for text in ("Job 'etl'", "Daily", ": clean", "Weekly", ": agg", "no key", ": report"):
            assert text in message

    def test_job_that_holds_part_of_a_linked_set(self):
        nodes = [
            node(_identity, "raw", ["cleaned", "stats"], name="clean"),
            node(_identity, "stats", None, name="log_stats"),
        ]
        catalog = _catalog(raw=_partitioned(DAILY), cleaned=_partitioned(DAILY))
        message = _plan_error(nodes, catalog, jobs={"logs": pipeline([nodes[1]])})
        for text in ("Job 'logs'", "holds 'log_stats'", "not 'clean'"):
            assert text in message


_PARTITIONED_CONFIG = {
    "type": "kedro_dagster.DagsterPartitionedDataset",
    "path": "data/archive",
    "dataset": {"type": "pandas.CSVDataset"},
}


class TestEntryThatCannotBeBuilt:
    """A broken catalog entry fails loading when a translated node uses it, and otherwise logs a warning."""

    BROKEN = pytest.mark.parametrize(
        ("config", "error", "reason"),
        [
            ({"type": "pandas.CSVDataset", "filepath": "a.csv", "save_ags": {}}, DatasetError, "save_ags"),
            ({"type": "pandas.CSVDatset", "filepath": "a.csv"}, DatasetError, "CSVDatset"),
            (
                {**_PARTITIONED_CONFIG, "partition": {"type": "dagster.MultiPartitionsDefinition"}},
                DatasetError,
                "Supported kinds",
            ),
            (
                {
                    **_PARTITIONED_CONFIG,
                    "partition": {"type": "dagster.DailyPartitionsDefinition", "start_dte": "2024-01-01"},
                },
                ValueError,
                "start_dte",
            ),
            (
                {
                    **_PARTITIONED_CONFIG,
                    "partition": STATIC,
                    "partition_mapping": {"copy": {"type": "dagster.TimeWindowPartitionMapping", "start_ofset": -1}},
                },
                ValueError,
                "start_ofset",
            ),
        ],
        ids=["argument", "class", "definition-kind", "definition-argument", "mapping-argument"],
    )
    NODES = (
        node(_identity, "raw", "archive", name="export"),
        node(_identity, "archive", "copy", name="publish"),
        node(_identity, "raw", "report", name="summarize"),
    )

    @staticmethod
    def _catalog(config):
        csv = {"type": "pandas.CSVDataset", "filepath": "a.csv"}
        return DataCatalog.from_config({"raw": csv, "copy": csv, "report": csv, "archive": config})

    @BROKEN
    @pytest.mark.parametrize("translated", ["export", "publish"], ids=["writer", "reader"])
    def test_translated_node_uses_it(self, config, error, reason, translated):
        with pytest.raises(error) as excinfo:
            _plan(self.NODES, self._catalog(config), jobs={}, translated=[translated])
        assert "ataset 'archive'" in str(excinfo.value)
        assert reason in str(excinfo.value)

    @BROKEN
    def test_only_nodes_that_are_not_translated_use_it(self, config, error, reason, caplog):
        with caplog.at_level("WARNING", logger="kedro_dagster._partitions"):
            plan = _plan(self.NODES, self._catalog(config), jobs={}, translated=["summarize"])
        messages = [record.getMessage() for record in caplog.records if record.name == "kedro_dagster._partitions"]
        assert len(messages) == 1
        for text in ("'archive'", "'export', 'publish'", reason):
            assert text in messages[0]
        assert frozenset({"export"}) in plan.grouping.linked_sets
        assert frozenset({"publish"}) in plan.grouping.linked_sets
        assert "archive" in plan.persisted
        assert plan.grouping.groups["export"] is None


RANGE = "kedro_dagster.range"


def _range_plan(nodes, translated=None, **kwargs):
    catalog = _catalog(
        raw=_partitioned(DAILY),
        cleaned=_partitioned(DAILY),
        regions_raw=_partitioned(STATIC),
        regions=_partitioned(STATIC),
        ref=_Dataset(),
    )
    jobs = None if translated is None else {"job": pipeline([n for n in nodes if n.name in translated])}
    return _plan(nodes, catalog, jobs=jobs, translated=translated, **kwargs)


def _range_error(nodes, **kwargs) -> str:
    with pytest.raises(ValueError) as error:
        _range_plan(nodes, **kwargs)
    return str(error.value)


class TestRangeRunOptIn:
    """Task 11.1: the tag `kedro_dagster.range`, the maximum of each node and the load-time checks."""

    def test_tagged_daily_node_gets_the_default_of_31(self):
        plan = _range_plan([node(_identity, "raw", "cleaned", name="clean", tags=[RANGE])])
        assert plan.range_maxima == {"clean": 31}

    def test_untagged_node_has_no_maximum(self):
        plan = _range_plan([node(_identity, "raw", "cleaned", name="clean")], max_keys_per_run=7)
        assert plan.range_maxima == {}

    def test_project_default(self):
        plan = _range_plan([node(_identity, "raw", "cleaned", name="clean", tags=[RANGE])], max_keys_per_run=7)
        assert plan.range_maxima == {"clean": 7}

    def test_node_value_wins_over_the_project_default(self):
        plan = _range_plan(
            [node(_identity, "raw", "cleaned", name="clean", tags=[RANGE])],
            max_keys_per_run=7,
            range_nodes={"clean": 90},
        )
        assert plan.range_maxima == {"clean": 90}

    def test_namespaced_node_is_named_by_its_dotted_name(self):
        nodes = pipeline(
            [node(_identity, "raw", "cleaned", name="load_sales", tags=[RANGE])],
            namespace="eu",
            inputs={"raw"},
            outputs={"cleaned"},
        ).nodes
        plan = _range_plan(nodes, range_nodes={"eu.load_sales": 60})
        assert plan.range_maxima == {"eu.load_sales": 60}

    def test_tagged_node_that_is_not_translated_can_be_named(self):
        nodes = [
            node(_identity, "raw", "cleaned", name="clean"),
            node(_identity, "ref", "regions", name="other", tags=[RANGE]),
        ]
        plan = _range_plan(nodes, translated=["clean"], range_nodes={"other": 5})
        assert plan.range_maxima == {"other": 5}

    def test_untagged_node_that_is_not_translated_cannot_be_named(self):
        nodes = [node(_identity, "raw", "cleaned", name="clean"), node(_identity, "ref", "regions", name="other")]
        message = _range_error(nodes, translated=["clean"], range_nodes={"other": 5})
        for text in ("`range_runs.nodes`", "'other'", f"'{RANGE}'"):
            assert text in message

    def test_named_node_that_no_pipeline_holds(self):
        message = _range_error(
            [node(_identity, "raw", "cleaned", name="clean", tags=[RANGE])], range_nodes={"load_sales": 5}
        )
        for text in ("`range_runs.nodes`", "'load_sales'", "no registered pipeline"):
            assert text in message

    def test_tagged_node_that_runs_with_no_key(self):
        message = _range_error([node(_identity, "ref", "out", name="summarize", tags=[RANGE])])
        for text in ("'summarize'", f"'{RANGE}'", "no partition key"):
            assert text in message

    def test_tagged_node_of_a_static_definition(self):
        message = _range_error([node(_identity, "regions_raw", "regions", name="split", tags=[RANGE])])
        for text in ("'split'", f"'{RANGE}'", "static 'eu', 'us'", "time-window definition"):
            assert text in message

    def test_tagged_node_that_declares_the_key_parameter(self):
        message = _range_error([
            node(_identity, ["raw", "params:partition_key"], "cleaned", name="clean", tags=[RANGE])
        ])
        for text in ("'clean'", f"'{RANGE}'", "'params:partition_key'", "'params:partition_start'"):
            assert text in message
