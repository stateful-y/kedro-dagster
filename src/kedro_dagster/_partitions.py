"""Group Kedro nodes by the partition key they run with, and resolve the keys of each read.

The load-time functions take a Kedro pipeline, its catalog and Dagster partition
definitions. They build the datasets of the catalog and log a warning for an entry that
cannot be built. The run-time functions read the partition keys of an op context, the
current time and, for a dynamic definition, the keys registered in the Dagster instance.
No function of this module builds a Dagster op, job, asset or IO manager. The Dagster
version switches for partition definitions stay in this module.
"""

from __future__ import annotations

from collections.abc import Collection, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from logging import getLogger
from typing import TYPE_CHECKING, Any

import dagster as dg
from kedro.io import DatasetError, MemoryDataset

from kedro_dagster.constants import DEFAULT_MAX_KEYS_PER_RUN, DEFAULT_PARTITION_PARAMS, RANGE_TAG
from kedro_dagster.datasets.nothing_dataset import DagsterNothingDataset
from kedro_dagster.datasets.partitioned_dataset import DagsterPartitionedDataset
from kedro_dagster.utils import (
    _is_param_name,
    describe_partitions_definition,
    format_dataset_name,
    format_node_name,
    get_dataset_from_catalog,
    get_partition_mapping,
)

try:
    # Dagster 1.11 and later read the current time and the instance from a loading context.
    # 1.11 does not export it publicly.
    from dagster._core.definitions.partitions.context import partition_loading_context
except ImportError:  # pragma: no cover, Dagster 1.10
    partition_loading_context = None

if TYPE_CHECKING:
    from dagster._core.instance import DynamicPartitionsStore
    from kedro.io import CatalogProtocol
    from kedro.pipeline import Pipeline
    from kedro.pipeline.node import Node

LOGGER = getLogger(__name__)

# kedro-mlflow classes that write into the MLflow run of the Dagster run. They are matched
# by name so that kedro-mlflow stays an optional dependency.
MLFLOW_MODEL_TRACKING_CLASSES = frozenset({"MlflowModelTrackingDataset"})
MLFLOW_METRIC_CLASSES = frozenset({"MlflowMetricDataset", "MlflowMetricHistoryDataset", "MlflowMetricsHistoryDataset"})

RUN_SCOPED_HINT = (
    "If each run writes its own copy, for example a row per run in a table or an MLflow artifact, "
    "set `metadata.run_scoped: true` in its catalog entry."
)


@dataclass(frozen=True)
class NodeGrouping:
    """Result of grouping the nodes of a pipeline by partition key.

    Parameters
    ----------
    groups : dict[str, PartitionsDefinition or None]
        Partition definition of the key group of each node, by node name. `None` is the
        no-key group, whose nodes run once with no partition key.
    linked_sets : tuple[frozenset[str], ...]
        Sets of node names linked by datasets that are not persisted. Each node is in
        exactly one set, and a node linked to no other node is a set of one.
    warnings : dict[str, str]
        Warning message by node name, for nodes that declare a partition parameter and run
        with no partition key.
    """

    groups: dict[str, dg.PartitionsDefinition | None]
    linked_sets: tuple[frozenset[str], ...]
    warnings: dict[str, str] = field(default_factory=dict)


def is_tracking_dataset(dataset: Any) -> bool:
    """Return whether a dataset writes into the open MLflow run and is read back from it.

    Such a dataset can only be read in the run that wrote it, so it links its writer and
    its readers like an in-memory dataset.

    Parameters
    ----------
    dataset : Any
        Kedro dataset instance.

    Returns
    -------
    bool
        `True` for a kedro-mlflow `MlflowModelTrackingDataset`, and for a kedro-mlflow
        metric dataset whose entry sets no `run_id`.
    """
    class_name = type(dataset).__name__
    if class_name in MLFLOW_MODEL_TRACKING_CLASSES:
        return True
    # The public `run_id` property returns the id of the open MLflow run when none is
    # configured, so the configured value is read from the private attribute.
    return class_name in MLFLOW_METRIC_CLASSES and getattr(dataset, "_run_id", None) is None


@dataclass(frozen=True)
class _CatalogEntry:
    """Result of building one catalog entry. `dataset` is `None` for an absent or a broken entry."""

    dataset: Any | None = None
    partitions_def: dg.PartitionsDefinition | None = None
    error: Exception | None = None


class _CatalogView:
    """Classify the datasets of a catalog, with one lookup per dataset name."""

    def __init__(self, catalog: CatalogProtocol):
        self._catalog = catalog
        self._entries: dict[str, _CatalogEntry] = {}

    def _entry(self, name: str) -> _CatalogEntry:
        """Return the catalog entry of a dataset, built once and kept."""
        if name not in self._entries:
            self._entries[name] = self._build(name)
        return self._entries[name]

    def _build(self, name: str) -> _CatalogEntry:
        """Build the dataset, its partition definition and its mappings, and keep the error of an entry that cannot be built."""
        try:
            dataset = get_dataset_from_catalog(self._catalog, name)
        except Exception as exc:
            return _CatalogEntry(error=exc)
        if not isinstance(dataset, DagsterPartitionedDataset):
            return _CatalogEntry(dataset=dataset)
        try:
            partitions_def = dataset._get_partitions_definition()
            dataset._get_partition_mappings()
        except ValueError as exc:
            # These messages do not name the dataset, and their cause holds the reason.
            error = ValueError(f"Dataset '{name}' cannot be built. {exc}: {exc.__cause__}")
            error.__cause__ = exc
            return _CatalogEntry(error=error)
        return _CatalogEntry(dataset=dataset, partitions_def=partitions_def)

    def dataset(self, name: str) -> Any | None:
        """Return the dataset object of a catalog entry, or `None` when it is absent or cannot be built."""
        return self._entry(name).dataset

    def error(self, name: str) -> Exception | None:
        """Return the error of a catalog entry that exists and cannot be built, or `None`."""
        return self._entry(name).error

    def partitions_def(self, name: str) -> dg.PartitionsDefinition | None:
        """Return the partition definition of a dataset, or `None` when it is not partitioned or cannot be built."""
        return self._entry(name).partitions_def

    def is_nothing(self, name: str) -> bool:
        """Whether the dataset is a `DagsterNothingDataset`."""
        return isinstance(self.dataset(name), DagsterNothingDataset)

    def is_tracking(self, name: str) -> bool:
        """Whether the dataset is a kedro-mlflow tracking dataset that can only be read in the run that wrote it."""
        return is_tracking_dataset(self.dataset(name))

    def links_nodes(self, name: str) -> bool:
        """Whether the dataset can only be read in the run that wrote it. An entry that cannot be built counts as persisted."""
        if _is_param_name(name) or self.error(name) is not None:
            return False
        dataset = self.dataset(name)
        return dataset is None or isinstance(dataset, MemoryDataset) or self.is_tracking(name)

    def is_run_scoped(self, name: str) -> bool:
        """Whether the catalog entry sets `metadata.run_scoped: true`: each run writes its own copy of the dataset."""
        metadata = getattr(self.dataset(name), "metadata", None) or {}
        return metadata.get("run_scoped") is True


class _DisjointSets:
    """Union-find over node names."""

    def __init__(self, names: Iterable[str]):
        self._parent = {name: name for name in names}

    def find(self, name: str) -> str:
        """Return the representative of the set that holds a name, shortening the path on the way."""
        while self._parent[name] != name:
            self._parent[name] = self._parent[self._parent[name]]
            name = self._parent[name]
        return name

    def union(self, first: str, second: str) -> None:
        """Merge the sets that hold two names."""
        self._parent[self.find(first)] = self.find(second)


def _quote(names: Iterable[str]) -> str:
    """Join names in single quotes, separated by commas."""
    return ", ".join(f"'{name}'" for name in names)


def _describe_datasets(datasets: Iterable[str], view: _CatalogView) -> str:
    """Join dataset names, each followed by its partition definition."""
    return ", ".join(f"'{name}' ({describe_partitions_definition(view.partitions_def(name))})" for name in datasets)


def _distinct_definitions_of(definitions: Iterable[dg.PartitionsDefinition | None]) -> list[dg.PartitionsDefinition]:
    """Return the distinct partition definitions, in order, without `None`."""
    distinct: list[dg.PartitionsDefinition] = []
    for partitions_def in definitions:
        if partitions_def is not None and partitions_def not in distinct:
            distinct.append(partitions_def)
    return distinct


def _distinct_definitions(datasets: Iterable[str], view: _CatalogView) -> list[dg.PartitionsDefinition]:
    """Return the distinct partition definitions of the datasets, in order."""
    return _distinct_definitions_of(view.partitions_def(name) for name in datasets)


def _check_entries(nodes: Iterable[Node], view: _CatalogView, checked: Collection[str]) -> None:
    """Raise the error of a catalog entry that cannot be built and that a checked node uses, and log the other ones."""
    broken: dict[str, list[str]] = {}
    for node in nodes:
        for dataset_name in dict.fromkeys([*node.inputs, *node.outputs]):
            error = view.error(dataset_name)
            if error is None:
                continue
            if node.name in checked:
                raise error
            broken.setdefault(dataset_name, []).append(node.name)
    for dataset_name, users in broken.items():
        LOGGER.warning(
            f"The catalog entry of '{dataset_name}' cannot be built. Only nodes of pipelines that are not translated "
            f"use it ({_quote(users)}), so the project still loads. {view.error(dataset_name)}"
        )


def group_nodes(
    pipeline: Pipeline,
    catalog: CatalogProtocol,
    partition_params: Collection[str],
    checked_nodes: Collection[str] | None = None,
) -> NodeGrouping:
    """Sort the nodes of a pipeline into groups that run with one partition key.

    A node runs per key of a definition when it writes a dataset partitioned by that
    definition and reads a partitioned dataset or declares a partition parameter, or when
    it writes no partitioned dataset, declares a partition parameter and reads datasets
    partitioned by that definition. Every other node runs with no key. Nodes linked by a
    dataset that can only be read in the run that wrote it (an in-memory dataset, a dataset
    absent from the catalog, or a kedro-mlflow tracking dataset) then share one group.

    A catalog entry that exists and cannot be built raises its error when a checked node
    uses it. Otherwise it logs a warning, and the dataset counts as persisted with no
    partition definition.

    Parameters
    ----------
    pipeline : Pipeline
        Kedro pipeline, usually the sum of every registered pipeline.
    catalog : CatalogProtocol
        Kedro catalog that holds the datasets of the pipeline.
    partition_params : Collection[str]
        Names of the project's partition parameters. A node declares one when
        `params:<name>` is one of its inputs.
    checked_nodes : Collection[str] or None
        Names of the nodes whose linked sets and catalog entries are checked. Errors in
        other sets are not raised. `None` checks every node.

    Returns
    -------
    NodeGrouping
        Group of every node, linked sets and warnings.

    Raises
    ------
    DatasetError
        If Kedro cannot build the dataset of a catalog entry that a checked node uses.
    ValueError
        If the partition definition or a partition mapping of such an entry cannot be
        built, or if a checked set cannot run with one partition key. For the sets, the
        message lists every error.
    """
    view = _CatalogView(catalog)
    nodes: list[Node] = list(pipeline.nodes)
    checked = {node.name for node in nodes} if checked_nodes is None else set(checked_nodes)
    _check_entries(nodes, view, checked)
    declared_params = {f"params:{name}" for name in partition_params}

    reads: dict[str, list[str]] = {}
    writes: dict[str, list[str]] = {}
    declares: dict[str, list[str]] = {}
    for node in nodes:
        reads[node.name] = [name for name in node.inputs if view.partitions_def(name) is not None]
        writes[node.name] = [name for name in node.outputs if view.partitions_def(name) is not None]
        declares[node.name] = [name for name in node.inputs if name in declared_params]

    errors: dict[str, list[str]] = {}  # node name -> errors, attached to the node's set later
    keyed: dict[str, dg.PartitionsDefinition] = {}

    for node in nodes:
        name = node.name
        written = _distinct_definitions(writes[name], view)
        read = _distinct_definitions(reads[name], view)
        if len(written) > 1:
            errors.setdefault(name, []).append(
                f"Node '{name}' writes datasets with different partition definitions: "
                f"{_describe_datasets(writes[name], view)}. "
                "A node writes the partitions of one definition: split the node."
            )
        elif written and (reads[name] or declares[name]):
            keyed[name] = written[0]
        elif not written and declares[name] and len(read) == 1:
            keyed[name] = read[0]
        elif not written and declares[name] and len(read) > 1:
            errors.setdefault(name, []).append(
                f"Node '{name}' declares {_quote(declares[name])} and reads datasets with different "
                f"partition definitions: {_describe_datasets(reads[name], view)}. A node that runs per key "
                "reads one definition: split the node, or remove the partition parameter so that it "
                "runs once with no key."
            )

    # Link nodes through datasets that can only be read in the run that wrote them.
    node_names = [node.name for node in nodes]
    disjoint = _DisjointSets(node_names)
    users: dict[str, list[str]] = {}
    for node in nodes:
        for dataset_name in [*node.inputs, *node.outputs]:
            users.setdefault(dataset_name, [])
            if node.name not in users[dataset_name]:
                users[dataset_name].append(node.name)
    linking = [name for name, names in users.items() if len(names) > 1 and view.links_nodes(name)]
    for dataset_name in linking:
        first, *others = users[dataset_name]
        for other in others:
            disjoint.union(first, other)

    members: dict[str, list[str]] = {}
    for name in node_names:
        members.setdefault(disjoint.find(name), []).append(name)
    set_linking: dict[str, list[str]] = {root: [] for root in members}
    for dataset_name in linking:
        set_linking[disjoint.find(users[dataset_name][0])].append(dataset_name)
    linked_sets = tuple(frozenset(names) for names in members.values())
    set_of = {name: linked_set for linked_set in linked_sets for name in linked_set}

    groups: dict[str, dg.PartitionsDefinition | None] = {name: keyed.get(name) for name in node_names}
    set_errors: list[tuple[frozenset[str], str]] = [
        (set_of[name], message) for name in node_names for message in errors.get(name, [])
    ]

    for root, ordered in members.items():
        members_set = set_of[root]
        keyed_nodes = [name for name in ordered if name in keyed]
        definitions = _distinct_definitions_of(keyed[name] for name in keyed_nodes)
        if len(definitions) > 1:
            described = ", ".join(f"'{name}' ({describe_partitions_definition(keyed[name])})" for name in keyed_nodes)
            set_errors.append((
                members_set,
                f"Nodes linked by datasets that are not persisted ({_quote(set_linking[root])}) must run in one run, "
                f"but they run per key of different partition definitions: {described}. "
                "Persist the linking datasets, or give these nodes one partition definition.",
            ))
            continue
        if not definitions:
            continue
        partitions_def = definitions[0]
        for name in ordered:
            groups[name] = partitions_def
            if name in keyed or name in errors or not writes[name]:
                continue
            node_linking = [dataset for dataset in set_linking[root] if name in users[dataset]]
            set_errors.append((
                members_set,
                f"Node '{name}' is linked to nodes that run per key "
                f"({describe_partitions_definition(partitions_def)}) by {_quote(node_linking)}, so it runs per "
                f"key too. It writes the partitioned dataset(s) {_quote(writes[name])}, but it reads no "
                "partitioned dataset and declares no partition parameter, so it cannot know which key to "
                f"write. Persist {_quote(node_linking)}, or give '{name}' a partitioned input or a partition "
                "parameter.",
            ))

    for node in nodes:
        name = node.name
        partitions_def = groups[name]
        if partitions_def is None or name in errors:
            continue
        for dataset_name in node.outputs:
            if (
                view.links_nodes(dataset_name)
                or view.partitions_def(dataset_name) is not None
                or view.is_nothing(dataset_name)
                or view.is_run_scoped(dataset_name)
            ):
                continue
            message = (
                f"Node '{name}' runs per key ({describe_partitions_definition(partitions_def)}) and writes "
                f"'{dataset_name}', which is persisted and not partitioned, so each run of a backfill would "
                f"overwrite it. Make '{dataset_name}' a DagsterPartitionedDataset, or write it from a node that "
                f"runs with no key. {RUN_SCOPED_HINT}"
            )
            if declares[name] and reads[name] and not writes[name]:
                message += (
                    f" '{name}' runs per key because it declares {_quote(declares[name])} and reads "
                    f"{_quote(reads[name])}: a partition parameter makes a node that reads partitioned data run "
                    "per key. If it is an ordinary parameter, rename the project's partition parameters with "
                    "`partition_params` in dagster.yml."
                )
            set_errors.append((set_of[name], message))

    raised = [message for members_set, message in set_errors if members_set & checked]
    if raised:
        raise ValueError("\n\n".join(raised))

    warnings = {
        name: (
            f"Node '{name}' declares {_quote(declares[name])} but runs with no partition key: it reads and "
            "writes no partitioned dataset and is not linked to a node that runs per key. The parameter "
            "keeps its value from the Kedro parameters. Rename the project's partition parameters with "
            "`partition_params` in dagster.yml to remove this warning."
        )
        for name in node_names
        if declares[name] and groups[name] is None and name not in errors
    }
    return NodeGrouping(groups=groups, linked_sets=linked_sets, warnings=warnings)


@dataclass(frozen=True)
class UpstreamKeys:
    """Keys of an upstream dataset that one run reads.

    With a time-window mapping, a period that begins before the `start` of the upstream
    definition, or ends after its `end`, is in neither tuple: it never becomes a partition.
    Both tuples are empty when every period that the run asks for is such a period or is
    excluded by the definition.

    Parameters
    ----------
    expected : tuple[str, ...]
        Keys that are partitions of the upstream definition. They must exist in storage.
    missing : tuple[str, ...]
        Keys that the run reads but that are not partitions of the upstream definition, in
        general because their period is not finished or the dynamic key is not registered.
    """

    expected: tuple[str, ...]
    missing: tuple[str, ...]


def _current_time() -> datetime:
    """Return the current time. Tests patch this function to fix the time."""
    return datetime.now(UTC)


@contextmanager
def _loading_context(current_time: datetime, instance: DynamicPartitionsStore | None) -> Generator[None]:
    """Set the time and the dynamic partitions store that Dagster reads partition keys with, on Dagster 1.11 and later."""
    if partition_loading_context is None:  # pragma: no cover, Dagster 1.10
        yield
        return
    with partition_loading_context(effective_dt=current_time, dynamic_partitions_store=instance):
        yield


def _last_partition_window(
    partitions_def: dg.TimeWindowPartitionsDefinition, current_time: datetime
) -> dg.TimeWindow | None:
    """Return the last complete window of a time-window definition at the given time, or `None`."""
    if partition_loading_context is None:  # pragma: no cover, Dagster 1.10
        return partitions_def.get_last_partition_window(current_time)  # ty: ignore[too-many-positional-arguments]
    return partitions_def.get_last_partition_window()


def _has_partition_key(
    partitions_def: dg.PartitionsDefinition,
    key: str,
    current_time: datetime,
    instance: DynamicPartitionsStore | None,
) -> bool:
    """Whether a definition holds a key at the given time, with the keys of a dynamic definition read from the instance."""
    if partition_loading_context is None:  # pragma: no cover, Dagster 1.10
        return partitions_def.has_partition_key(
            key,
            current_time=current_time,  # ty: ignore[unknown-argument]
            dynamic_partitions_store=instance,  # ty: ignore[unknown-argument]
        )
    if isinstance(partitions_def, dg.DynamicPartitionsDefinition):
        return partitions_def.has_partition_key(key, dynamic_partitions_store=instance)
    return partitions_def.has_partition_key(key)


def default_partition_mapping(
    downstream_def: dg.PartitionsDefinition, upstream_def: dg.PartitionsDefinition
) -> dg.PartitionMapping | None:
    """Return the mapping that applies when the upstream dataset declares none.

    Parameters
    ----------
    downstream_def : PartitionsDefinition
        Definition of the reading node's group.
    upstream_def : PartitionsDefinition
        Definition of the dataset that the node reads.

    Returns
    -------
    PartitionMapping or None
        Identity for equal definitions, a time-window mapping for two time-window
        definitions, and `None` when no default applies.
    """
    if downstream_def == upstream_def:
        return dg.IdentityPartitionMapping()
    if isinstance(downstream_def, dg.TimeWindowPartitionsDefinition) and isinstance(
        upstream_def, dg.TimeWindowPartitionsDefinition
    ):
        return dg.TimeWindowPartitionMapping()
    return None


def _prev_window(partitions_def: dg.TimeWindowPartitionsDefinition, moment: datetime) -> dg.TimeWindow:
    """Return the period that ends at or before a time, ignoring the range of the definition."""
    # `respect_bounds` is passed by keyword: on Dagster 1.10 another parameter takes its position.
    window = partitions_def.get_prev_partition_window(moment, respect_bounds=False)
    if window is None:  # pragma: no cover, never returned when bounds are not respected
        raise ValueError(f"No period before {moment}.")
    return window


def _next_window(partitions_def: dg.TimeWindowPartitionsDefinition, moment: datetime) -> dg.TimeWindow:
    """Return the period that starts at or after a time, ignoring the range of the definition."""
    window = partitions_def.get_next_partition_window(moment, respect_bounds=False)
    if window is None:  # pragma: no cover, never returned when bounds are not respected
        raise ValueError(f"No period after {moment}.")
    return window


def _shift(partitions_def: dg.TimeWindowPartitionsDefinition, bound: datetime, offset: int) -> datetime:
    """Move a window bound by a number of periods of the definition."""
    for _ in range(-offset):
        bound = _prev_window(partitions_def, bound).start
    for _ in range(offset):
        bound = _next_window(partitions_def, bound).end
    return bound


def _time_window_keys(
    downstream_def: dg.TimeWindowPartitionsDefinition,
    upstream_def: dg.TimeWindowPartitionsDefinition,
    mapping: dg.TimeWindowPartitionMapping,
    key: str,
    last_window: dg.TimeWindow | None,
) -> tuple[list[str], list[str]]:
    """Return the upstream keys that one downstream key reads: those that exist at the given time, then those that do not exist yet."""
    window = downstream_def.time_window_for_partition_key(key)
    start = _shift(downstream_def, window.start, mapping.start_offset).timestamp()
    end = _shift(downstream_def, window.end, mapping.end_offset).timestamp()
    upstream_start = upstream_def.start.timestamp()
    upstream_end = upstream_def.end.timestamp() if upstream_def.end is not None else None
    last_end = last_window.end.timestamp() if last_window is not None else None

    expected: list[str] = []
    missing: list[str] = []
    # Both methods skip excluded periods. For a time inside a period, `get_next_partition_window`
    # returns the next period, so the first overlapping period starts where the one before ends.
    period = _next_window(upstream_def, _prev_window(upstream_def, datetime.fromtimestamp(start, UTC)).end)
    while period.start.timestamp() < end:
        period_start, period_end = period.start.timestamp(), period.end.timestamp()
        if period_end > start and period_start >= upstream_start:
            if upstream_end is not None and period_end > upstream_end:
                pass  # The period never becomes a partition.
            elif last_end is not None and period_end <= last_end:
                expected.append(upstream_def.get_partition_key_for_timestamp(period_start))
            else:
                missing.append(upstream_def.get_partition_key_for_timestamp(period_start))
        period = _next_window(upstream_def, period.end)
    return expected, missing


def resolve_upstream_keys(
    downstream_def: dg.PartitionsDefinition,
    upstream_def: dg.PartitionsDefinition,
    mapping: dg.PartitionMapping | None,
    keys: Sequence[str],
    *,
    instance: DynamicPartitionsStore | None = None,
    current_time: datetime | None = None,
) -> UpstreamKeys:
    """Return the keys of an upstream dataset that a run reads.

    Parameters
    ----------
    downstream_def : PartitionsDefinition
        Definition of the reading node's group, which is the definition of the run.
    upstream_def : PartitionsDefinition
        Definition of the dataset that the node reads.
    mapping : PartitionMapping or None
        Mapping declared on the upstream dataset for this read, or `None` for the default.
    keys : Sequence[str]
        Keys of the run: the run key, or every key of a range.
    instance : DynamicPartitionsStore or None
        Dagster instance, read only when the upstream definition is dynamic.
    current_time : datetime or None
        Time at which the partitions are evaluated. Defaults to now.

    Returns
    -------
    UpstreamKeys
        Keys to read, and keys that are not partitions of the upstream definition. Each key
        appears once, in the order of the run keys, or in the order of the upstream
        definition for a `StaticPartitionMapping`. Periods outside the start and the end of
        an upstream time-window definition appear in neither tuple.

    Raises
    ------
    ValueError
        If no mapping is declared and no default applies, or the mapping kind does not
        fit the definitions.
    """
    current_time = current_time or _current_time()
    if mapping is None:
        mapping = default_partition_mapping(downstream_def, upstream_def)
    if mapping is None:
        raise ValueError(
            f"No partition mapping applies from {describe_partitions_definition(upstream_def)} to "
            f"{describe_partitions_definition(downstream_def)}."
        )

    expected: dict[str, None] = {}
    missing: dict[str, None] = {}
    with _loading_context(current_time, instance):
        if isinstance(mapping, dg.IdentityPartitionMapping):
            for key in keys:
                target = expected if _has_partition_key(upstream_def, key, current_time, instance) else missing
                target[key] = None
        elif isinstance(mapping, dg.TimeWindowPartitionMapping) and (
            isinstance(downstream_def, dg.TimeWindowPartitionsDefinition)
            and isinstance(upstream_def, dg.TimeWindowPartitionsDefinition)
        ):
            last_window = _last_partition_window(upstream_def, current_time)
            for key in keys:
                found, absent = _time_window_keys(downstream_def, upstream_def, mapping, key, last_window)
                expected.update(dict.fromkeys(found))
                missing.update(dict.fromkeys(absent))
        elif isinstance(mapping, dg.StaticPartitionMapping):
            result = mapping.get_upstream_mapped_partitions_result_for_partitions(
                downstream_def.subset_with_partition_keys(keys), downstream_def, upstream_def
            )
            # Dagster returns a set, whose order changes from one process to the next.
            selected = set(result.partitions_subset.get_partition_keys())
            expected.update(dict.fromkeys(key for key in upstream_def.get_partition_keys() if key in selected))
        else:
            raise ValueError(
                f"Partition mapping {type(mapping).__name__} does not apply from "
                f"{describe_partitions_definition(upstream_def)} to {describe_partitions_definition(downstream_def)}."
            )
    return UpstreamKeys(expected=tuple(expected), missing=tuple(missing))


@dataclass(frozen=True)
class AssetPlan:
    """Plan of one graph-backed asset: the nodes of a linked set, or of linked sets merged.

    Parameters
    ----------
    nodes : frozenset[str]
        Names of the Kedro nodes of the asset.
    graph_name : str
        Name of the Dagster graph of the asset.
    partitions_def : PartitionsDefinition or None
        Partition definition of the asset, `None` for the no-key group.
    """

    nodes: frozenset[str]
    graph_name: str
    partitions_def: dg.PartitionsDefinition | None


@dataclass(frozen=True)
class PartitionPlan:
    """Result of the load-time partition step, shared by the catalog, node and pipeline translators.

    Parameters
    ----------
    grouping : NodeGrouping
        Group and linked set of every node of the registered pipelines.
    job_partitions : dict[str, PartitionsDefinition or None]
        Partition definition of each declared job, `None` for a job with no key.
    assets : tuple[AssetPlan, ...]
        One plan per graph-backed asset of the translated nodes. A linked set in which no
        node writes a persisted dataset has no asset, so it has no plan here.
    dataset_assets : dict[str, AssetPlan]
        Asset plan of each persisted dataset written by a translated node.
    mappings : dict[tuple[str, str], PartitionMapping]
        Resolved mapping of each partitioned read of a keyed translated node, keyed by
        (node name, input dataset name).
    partition_params : tuple[str, ...]
        Names of the key, start and end partition parameters of the project.
    writers : dict[str, str]
        Name of the node that writes each dataset, over every registered pipeline.
    job_nodes : dict[str, frozenset[str]]
        Names of the nodes of each declared job, by job name.
    persisted : frozenset[str]
        Datasets of the registered pipelines that are persisted: not a parameter, and
        readable in another run than the one that wrote them. A kedro-mlflow tracking
        dataset that no node reads is persisted too.
    tracking_sets : tuple[frozenset[str], ...]
        Linked sets that a kedro-mlflow tracking dataset links, as node names.
    range_maxima : dict[str, int]
        Maximum number of keys per range run of each node tagged ``kedro_dagster.range``,
        by node name.
    """

    grouping: NodeGrouping
    job_partitions: dict[str, dg.PartitionsDefinition | None]
    assets: tuple[AssetPlan, ...]
    dataset_assets: dict[str, AssetPlan]
    mappings: dict[tuple[str, str], dg.PartitionMapping]
    partition_params: tuple[str, ...]
    writers: dict[str, str]
    job_nodes: dict[str, frozenset[str]]
    persisted: frozenset[str]
    tracking_sets: tuple[frozenset[str], ...]
    range_maxima: dict[str, int]


def partition_param_values(
    context: dg.OpExecutionContext, partition_params: Sequence[str], partitions_def: dg.PartitionsDefinition | None
) -> dict[str, str]:
    """Return the value of each partition parameter in the run of an op (design D7).

    Parameters
    ----------
    context : OpExecutionContext
        Context of the op.
    partition_params : Sequence[str]
        Names of the key, start and end parameters.
    partitions_def : PartitionsDefinition or None
        Definition of the node's group.

    Returns
    -------
    dict[str, str]
        Value by parameter name. The key parameter gets the key of a run with a partition
        key. A range run leaves it out, also when its range holds one key, so the node gets
        its Kedro value. The start and end parameters get the bounds of the run's time
        window, in ISO 8601 format, for a time-window definition. Empty for a run with no key.
    """
    key_param, start_param, end_param = partition_params
    if partitions_def is None or not (context.has_partition_key or context.has_partition_key_range):
        return {}
    values = {}
    if context.has_partition_key:
        values[key_param] = context.partition_key
    if isinstance(partitions_def, dg.TimeWindowPartitionsDefinition):
        window = context.partition_time_window
        values[start_param] = window.start.isoformat()
        values[end_param] = window.end.isoformat()
    return values


def _with_entry(container: Any, path: Sequence[str], value: Any) -> Any:
    """Return a copy of `container` whose existing entry at `path` is `value`, or `container` unchanged."""
    if not isinstance(container, dict) or path[0] not in container:
        return container
    copied = dict(container)
    copied[path[0]] = value if len(path) == 1 else _with_entry(container[path[0]], path[1:], value)
    return copied


def replace_partition_params(inputs: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    """Replace the partition parameters in the inputs of a node (design D7).

    Each parameter is replaced where the node receives it: as the exact input
    ``params:<name>``, inside a declared parameter group at the nested path that leads
    to ``<name>``, and inside the whole ``parameters`` dictionary. Inside a dictionary
    only an existing entry is replaced.

    Parameters
    ----------
    inputs : dict[str, Any]
        Inputs of the node, by Kedro dataset name. It is not modified.
    values : dict[str, Any]
        Value by parameter name, as `partition_param_values` returns it. A name may hold
        dots for a nested parameter.

    Returns
    -------
    dict[str, Any]
        Inputs with the parameters replaced.

    Examples
    --------
    >>> inputs = {"params:dates": {"run_date": "x", "lag": 1}, "parameters": {"other": 2}}
    >>> replace_partition_params(inputs, {"dates.run_date": "2024-01-02"})
    {'params:dates': {'run_date': '2024-01-02', 'lag': 1}, 'parameters': {'other': 2}}
    """
    replaced = dict(inputs)
    for name, value in values.items():
        path = name.split(".")
        if f"params:{name}" in replaced:
            replaced[f"params:{name}"] = value
        for depth in range(1, len(path)):
            group = f"params:{'.'.join(path[:depth])}"
            if group in replaced:
                replaced[group] = _with_entry(replaced[group], path[depth:], value)
        if "parameters" in replaced:
            replaced["parameters"] = _with_entry(replaced["parameters"], path, value)
    return replaced


def describe_partition_mapping(mapping: dg.PartitionMapping) -> str:
    """Return a short text that names a partition mapping in an error message.

    Parameters
    ----------
    mapping : PartitionMapping
        Partition mapping.

    Returns
    -------
    str
        Description of the mapping.
    """
    if isinstance(mapping, dg.TimeWindowPartitionMapping):
        return f"TimeWindowPartitionMapping(start_offset={mapping.start_offset}, end_offset={mapping.end_offset})"
    return type(mapping).__name__


def _is_time_window(partitions_def: dg.PartitionsDefinition) -> bool:
    """Whether a partition definition is a time-window definition."""
    return isinstance(partitions_def, dg.TimeWindowPartitionsDefinition)


def _definition_kind(partitions_def: dg.PartitionsDefinition) -> str:
    """Return the kind of a partition definition: time-window, dynamic or static."""
    if _is_time_window(partitions_def):
        return "time-window"
    if isinstance(partitions_def, dg.DynamicPartitionsDefinition):
        return "dynamic"
    return "static"


def _strongly_connected(nodes: list[str], edges: dict[str, set[str]]) -> list[list[str]]:
    """Return the strongly connected components of a directed graph (Tarjan), each in input order."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[list[str]] = []
    order = {name: position for position, name in enumerate(nodes)}

    def visit(start: str) -> None:
        """Walk the graph from one node without recursion, and record each component it closes."""
        work = [(start, iter(sorted(edges.get(start, ()), key=order.__getitem__)))]
        index[start] = low[start] = len(index)
        stack.append(start)
        on_stack.add(start)
        while work:
            current, children = work[-1]
            child = next(children, None)
            if child is not None:
                if child not in index:
                    index[child] = low[child] = len(index)
                    stack.append(child)
                    on_stack.add(child)
                    work.append((child, iter(sorted(edges.get(child, ()), key=order.__getitem__))))
                elif child in on_stack:
                    low[current] = min(low[current], index[child])
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[current])
            if low[current] == index[current]:
                component = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == current:
                        break
                components.append(sorted(component, key=order.__getitem__))

    for name in nodes:
        if name not in index:
            visit(name)
    return components


def _kedro_parameters(catalog: CatalogProtocol) -> dict[str, Any] | None:
    """Return the Kedro parameters held by the catalog, or `None` when it holds none."""
    try:
        parameters = catalog.load("parameters")
    except DatasetError:
        return None
    return parameters if isinstance(parameters, dict) else None


def _has_parameter(parameters: dict[str, Any], name: str) -> bool:
    """Whether `name`, with dots for nested entries, is a Kedro parameter."""
    value: Any = parameters
    for part in name.split("."):
        if not isinstance(value, dict) or part not in value:
            return False
        value = value[part]
    return True


class _PlanBuilder:
    """Build a `PartitionPlan`. Each method raises the errors of one check."""

    def __init__(
        self,
        pipeline: Pipeline,
        catalog: CatalogProtocol,
        jobs: dict[str, Pipeline],
        translated: set[str],
        partition_params: Collection[str],
        current_time: datetime | None,
    ):
        self.view = _CatalogView(catalog)
        self.config_resolver = getattr(catalog, "config_resolver", None) or getattr(catalog, "_config_resolver", None)
        self.nodes = {node.name: node for node in pipeline.nodes}
        self.order = list(self.nodes)
        self.jobs = jobs
        self.translated = translated
        self.partition_params = tuple(partition_params)
        self.key_param = self.partition_params[0]
        self.parameters = _kedro_parameters(catalog)
        self.current_time = current_time
        self.grouping = group_nodes(pipeline, catalog, partition_params, checked_nodes=translated)
        self.writer = {output: name for name, node in self.nodes.items() for output in node.outputs}
        self.read = {dataset for node in self.nodes.values() for dataset in node.inputs}

    def _writes_partitioned(self, name: str) -> list[str]:
        """Return the partitioned datasets that a node writes."""
        return [dataset for dataset in self.nodes[name].outputs if self.view.partitions_def(dataset) is not None]

    def _is_persisted(self, dataset_name: str) -> bool:
        """Whether a dataset is stored outside the run, so that it is an asset and does not link its writer to its readers."""
        if _is_param_name(dataset_name):
            return False
        # A tracking dataset that no node reads links nothing: it is an asset output, so that
        # its writer runs in asset runs.
        if self.view.is_tracking(dataset_name) and dataset_name not in self.read:
            return True
        return not self.view.links_nodes(dataset_name)

    def check_parameters(self) -> None:
        """Check the partition parameters that the translated nodes declare as exact inputs.

        A catalog with no ``parameters`` entry skips the check that the parameters exist.
        """
        errors = []
        window_params = self.partition_params[1:]
        for name in self.order:
            if name not in self.translated:
                continue
            group = self.grouping.groups[name]
            for param in self.partition_params:
                if f"params:{param}" not in self.nodes[name].inputs:
                    continue
                if self.parameters is not None and not _has_parameter(self.parameters, param):
                    errors.append(
                        f"Node '{name}' declares 'params:{param}', a partition parameter, but '{param}' is not in "
                        "the Kedro parameters. Add it to parameters.yml: the node receives that value when it runs "
                        "with no key, and with `kedro run`."
                    )
                if (
                    param in window_params
                    and group is not None
                    and not isinstance(group, dg.TimeWindowPartitionsDefinition)
                ):
                    errors.append(
                        f"Node '{name}' declares 'params:{param}' and runs per key of "
                        f"{describe_partitions_definition(group)}, which has no time window, so the parameter has no "
                        "value to receive. Remove it from the node's inputs, or give the node's datasets a "
                        "time-window definition."
                    )
        if errors:
            raise ValueError("\n\n".join(errors))

    def range_maxima(self, default: int, configured: Mapping[str, int | None]) -> dict[str, int]:
        """Resolve the maximum of each node that opts in to range runs, and check the opt-ins.

        A node's maximum is its value in ``configured``, else ``default``.
        """
        errors = []
        for name in configured:
            node = self.nodes.get(name)
            if node is None:
                errors.append(
                    f"`range_runs.nodes` names the node '{name}', which no registered pipeline holds. Use the Kedro "
                    "node name, with its namespace, or remove the entry."
                )
            elif RANGE_TAG not in node.tags:
                errors.append(
                    f"`range_runs.nodes` names the node '{name}', which does not carry the tag '{RANGE_TAG}'. Add "
                    "the tag to the node, or remove the entry."
                )
        maxima: dict[str, int] = {}
        for name in self.order:
            node = self.nodes[name]
            if RANGE_TAG not in node.tags:
                continue
            maxima[name] = configured.get(name) or default
            if name not in self.translated:
                continue
            group = self.grouping.groups[name]
            if group is None:
                errors.append(
                    f"Node '{name}' carries the tag '{RANGE_TAG}', but it runs with no partition key, so it has no "
                    "range of keys to process. Remove the tag."
                )
            elif not isinstance(group, dg.TimeWindowPartitionsDefinition):
                errors.append(
                    f"Node '{name}' carries the tag '{RANGE_TAG}' and runs per key of "
                    f"{describe_partitions_definition(group)}, which has no time window. Range runs need a "
                    "time-window definition. Remove the tag."
                )
            if f"params:{self.key_param}" in node.inputs:
                errors.append(
                    f"Node '{name}' carries the tag '{RANGE_TAG}' and declares 'params:{self.key_param}'. A range "
                    f"run covers several keys, so that parameter has no single value. Read the window from "
                    f"'params:{self.partition_params[1]}' and 'params:{self.partition_params[2]}', or remove the tag."
                )
        if errors:
            raise ValueError("\n\n".join(errors))
        return maxima

    def job_partitions(self) -> dict[str, dg.PartitionsDefinition | None]:
        """Return the partition definition of each declared job, or `None` for a job with no key.

        Raises an error when a job holds part of a linked set, or nodes of several groups.
        """
        groups = self.grouping.groups
        result: dict[str, dg.PartitionsDefinition | None] = {}
        for job_name, job_pipeline in self.jobs.items():
            names = [node.name for node in job_pipeline.nodes]
            held = set(names)
            for linked_set in self.grouping.linked_sets:
                if held & linked_set and not linked_set <= held:
                    inside = [name for name in self.order if name in linked_set and name in held]
                    outside = [name for name in self.order if name in linked_set and name not in held]
                    raise ValueError(
                        f"Job '{job_name}' holds {_quote(inside)} but not {_quote(outside)}. These nodes are linked "
                        "by datasets that are not persisted, so they must run in one run: add the missing nodes to "
                        "the job, or persist the datasets that link them."
                    )
            job_groups: list[dg.PartitionsDefinition | None] = []
            for name in names:
                if groups[name] not in job_groups:
                    job_groups.append(groups[name])
            if len(job_groups) > 1:
                raise ValueError(self._spanning_job_message(job_name, names, job_groups))
            result[job_name] = job_groups[0] if job_groups else None
        return result

    def _spanning_job_message(
        self, job_name: str, names: list[str], job_groups: list[dg.PartitionsDefinition | None]
    ) -> str:
        """Return the error of a job that holds nodes of several groups, with the nodes of each group."""
        rows = []
        for partitions_def in job_groups:
            members = [name for name in names if self.grouping.groups[name] == partitions_def]
            label = describe_partitions_definition(partitions_def)
            datasets = [
                dataset
                for name in members
                for dataset in [*self.nodes[name].outputs, *self.nodes[name].inputs]
                if partitions_def is not None and self.view.partitions_def(dataset) == partitions_def
            ]
            if datasets:
                label += f" ('{datasets[0]}')"
            rows.append((label, members))
        width = max(len(label) for label, _ in rows)
        lines = [f"  {label.ljust(width)} : {', '.join(members)}" for label, members in rows]
        return (
            f"Job '{job_name}' cannot run with one partition key:\n"
            + "\n".join(lines)
            + "\nPut each group in its own job, for example with `to_outputs` and `from_inputs`, or `node_names`.\n"
            "A node runs per key when it writes a partitioned dataset and reads one or declares a partition "
            "parameter, or when it reads one and declares a partition parameter "
            f"({', '.join(f'`params:{name}`' for name in self.partition_params)})."
        )

    def merged_sets(self) -> list[tuple[frozenset[str], dg.PartitionsDefinition | None]]:
        """Return the translated linked sets with their partition definition, merged when their assets depend on each other.

        Raises an error when merged sets run with different partition keys.
        """
        sets = [linked_set for linked_set in self.grouping.linked_sets if linked_set & self.translated]
        set_ids = {name: position for position, linked_set in enumerate(sets) for name in linked_set}
        labels = [str(position) for position in range(len(sets))]
        edges: dict[str, set[str]] = {}
        connecting: dict[tuple[int, int], list[str]] = {}
        for position, linked_set in enumerate(sets):
            for name in linked_set:
                for dataset in self.nodes[name].inputs:
                    writer = self.writer.get(dataset)
                    if writer is None or writer not in set_ids or set_ids[writer] == position:
                        continue
                    if self._is_persisted(dataset):
                        edges.setdefault(str(set_ids[writer]), set()).add(str(position))
                        connecting.setdefault((set_ids[writer], position), []).append(dataset)

        merged_sets = []
        for component in _strongly_connected(labels, edges):
            members = [sets[int(label)] for label in component]
            merged = frozenset().union(*members)
            groups = [self.grouping.groups[next(iter(linked_set))] for linked_set in members]
            if any(group != groups[0] for group in groups):
                described = "; ".join(
                    f"{_quote(name for name in self.order if name in linked_set)} "
                    f"({describe_partitions_definition(group)})"
                    for linked_set, group in zip(members, groups, strict=True)
                )
                datasets = sorted({
                    dataset
                    for first in component
                    for second in component
                    for dataset in connecting.get((int(first), int(second)), [])
                })
                raise ValueError(
                    f"The assets of these sets of nodes depend on each other through {_quote(datasets)}, so they are "
                    f"built as one asset, but they run with different partition keys: {described}. Give these nodes "
                    "one partition definition, or persist the dataset that links the nodes of one set."
                )
            merged_sets.append((merged, groups[0]))
        return merged_sets

    def assets(
        self, merged_sets: Iterable[tuple[frozenset[str], dg.PartitionsDefinition | None]]
    ) -> tuple[AssetPlan, ...]:
        """Return the asset plan of each set in which a node writes a persisted dataset.

        A set with no such node has no asset, so its graph name is not checked.
        """
        # A persisted dataset that no translated node writes has an `AssetSpec`, which shares the
        # `named_assets` mapping with the graph-backed assets.
        spec_names = {
            format_dataset_name(dataset): dataset
            for name in self.order
            if name in self.translated
            for dataset in self.nodes[name].inputs
            if self.writer.get(dataset) not in self.translated and self._is_persisted(dataset)
        }
        return tuple(
            AssetPlan(nodes=nodes, graph_name=self._graph_name(nodes, spec_names), partitions_def=partitions_def)
            for nodes, partitions_def in merged_sets
            if any(self._is_persisted(dataset) for name in nodes for dataset in self.nodes[name].outputs)
        )

    def _graph_name(self, nodes: frozenset[str], spec_names: Mapping[str, str]) -> str:
        """Return the name of the graph of a set, after its first node, and check that no node and no dataset asset has it."""
        written = {dataset for name in nodes for dataset in self.nodes[name].outputs}
        roots = [name for name in nodes if not any(dataset in written for dataset in self.nodes[name].inputs)]
        first = min(roots or nodes)
        graph_name = f"{format_node_name(first)}_set"
        clashes = [name for name in self.order if name in self.translated and format_node_name(name) == graph_name]
        if clashes:
            raise ValueError(
                f"The asset of the nodes linked to '{first}' is a Dagster graph named '{graph_name}', which is also "
                f"the Dagster name of node '{clashes[0]}'. Rename node '{clashes[0]}'."
            )
        if graph_name in spec_names:
            dataset = spec_names[graph_name]
            raise ValueError(
                f"The asset of the nodes linked to '{first}' is a Dagster graph named '{graph_name}', which is also "
                f"the Dagster name of the dataset '{dataset}', an asset that no translated node writes. Rename node "
                f"'{first}' or dataset '{dataset}'."
            )
        return graph_name

    def mappings(
        self, merged_sets: Iterable[tuple[frozenset[str], dg.PartitionsDefinition | None]]
    ) -> dict[tuple[str, str], dg.PartitionMapping]:
        """Return the partition mapping of each read of a partitioned dataset by a node of a keyed set."""
        table: dict[tuple[str, str], dg.PartitionMapping] = {}
        for nodes, partitions_def in merged_sets:
            if partitions_def is None:
                continue
            for name in [name for name in self.order if name in nodes]:
                for dataset in self.nodes[name].inputs:
                    upstream_def = self.view.partitions_def(dataset)
                    if upstream_def is not None:
                        table[(name, dataset)] = self._resolve(name, dataset, partitions_def, upstream_def)
        return table

    def check_asset_mappings(
        self, assets: Iterable[AssetPlan], mappings: Mapping[tuple[str, str], dg.PartitionMapping]
    ) -> None:
        """Raise an error when two nodes of one asset read one dataset that the asset does not write with different mappings."""
        for asset in assets:
            first_reads: dict[str, tuple[str, dg.PartitionMapping]] = {}
            for (name, dataset), mapping in mappings.items():
                if name not in asset.nodes or self.writer.get(dataset) in asset.nodes:
                    continue
                first_name, first_mapping = first_reads.setdefault(dataset, (name, mapping))
                if mapping == first_mapping:
                    continue
                described = " and ".join(
                    f"{describe_partition_mapping(read_mapping)} for '{reader}'"
                    + (f", which writes {_quote(written)}," if (written := self._writes_partitioned(reader)) else "")
                    for reader, read_mapping in ((first_name, first_mapping), (name, mapping))
                )
                raise ValueError(
                    f"Nodes '{first_name}' and '{name}' are built into one asset ('{asset.graph_name}'), which runs "
                    f"per key of {describe_partitions_definition(asset.partitions_def)}, and read "
                    f"{_describe_datasets([dataset], self.view)} with different partition mappings: "
                    f"{described.rstrip(',')}. An asset reads each upstream dataset with one mapping: declare one "
                    "mapping, or persist the dataset that links the nodes."
                )

    def _read_context(self, name: str, dataset: str, partitions_def: dg.PartitionsDefinition) -> str:
        """Return the start of the error messages about a read: the node, its definition, the datasets it writes and the dataset it reads."""
        written = self._writes_partitioned(name)
        writes = f" and writes {_quote(written)}" if written else ""
        return (
            f"Node '{name}' runs per key of {describe_partitions_definition(partitions_def)}{writes}, and reads "
            f"'{dataset}' ({describe_partitions_definition(self.view.partitions_def(dataset))})"
        )

    def _resolve(
        self,
        name: str,
        dataset: str,
        partitions_def: dg.PartitionsDefinition,
        upstream_def: dg.PartitionsDefinition,
    ) -> dg.PartitionMapping:
        """Return the mapping of a read: the declared one, else the default one, and check that it fits the two definitions."""
        written = self._writes_partitioned(name)
        context = self._read_context(name, dataset, partitions_def)
        upstream = self.view.dataset(dataset)
        if not isinstance(upstream, DagsterPartitionedDataset):  # pragma: no cover, only partitioned reads get here
            raise TypeError(f"Dataset '{dataset}' is not a DagsterPartitionedDataset.")
        declared_mappings = upstream._get_partition_mappings()

        declared: list[tuple[str, dg.PartitionMapping | None]] = [
            (output, get_partition_mapping(declared_mappings, [output], self.config_resolver)) for output in written
        ]
        distinct = {repr(mapping) for _, mapping in declared}
        if len(distinct) > 1:
            described = ", ".join(
                f"'{output}' ({describe_partition_mapping(mapping) if mapping else 'none'})"
                for output, mapping in declared
            )
            raise ValueError(
                f"{context} with different partition mappings for the datasets it writes: {described}. A node reads "
                "one set of keys per run: declare the same mapping for each of its partitioned outputs."
            )
        mapping = declared[0][1] if declared else None

        if mapping is None:
            mapping = default_partition_mapping(partitions_def, upstream_def)
            if mapping is None:
                raise ValueError(self._no_default_message(name, dataset, context, partitions_def, upstream_def))
        self._check_fit(name, dataset, context, mapping, partitions_def, upstream_def, upstream)
        return mapping

    def _no_default_message(
        self,
        name: str,
        dataset: str,
        context: str,
        partitions_def: dg.PartitionsDefinition,
        upstream_def: dg.PartitionsDefinition,
    ) -> str:
        """Return the error of a read that no default mapping covers, with the fix that applies to the node."""
        written = self._writes_partitioned(name)
        if not written:
            return (
                f"{context}. The two definitions differ and no mapping can apply to this read: a mapping is "
                f"keyed by a dataset that the reading node writes, and '{name}' writes no partitioned dataset. "
                f"Give '{name}' a partitioned output, or move the read to a job with no key."
            )
        kind, upstream_kind = _definition_kind(partitions_def), _definition_kind(upstream_def)
        if kind == upstream_kind:
            return (
                f"{context}. The two {kind} definitions differ, so declare a mapping for '{written[0]}' under "
                f"`partition_mapping` in the catalog entry of '{dataset}'."
            )
        return (
            f"{context}. Reading a {upstream_kind} dataset per key of a {kind} definition is not supported. Read "
            f"'{dataset}' from a collector, a node that runs with no key, and write '{written[0]}' from a writer "
            "of all keys."
        )

    def _check_fit(
        self,
        name: str,
        dataset: str,
        context: str,
        mapping: dg.PartitionMapping,
        partitions_def: dg.PartitionsDefinition,
        upstream_def: dg.PartitionsDefinition,
        upstream: DagsterPartitionedDataset,
    ) -> None:
        """Raise an error when a mapping does not fit the two definitions or the keys it maps."""
        described = describe_partition_mapping(mapping)
        if isinstance(mapping, dg.TimeWindowPartitionMapping):
            if not (_is_time_window(partitions_def) and _is_time_window(upstream_def)):
                raise ValueError(f"{context} with {described}, which needs two time-window definitions.")
            if mapping.allow_nonexistent_upstream_partitions:
                raise ValueError(
                    f"{context} with a mapping that sets `allow_nonexistent_upstream_partitions`, which kedro-dagster "
                    f"does not use. Set `allow_missing_partitions: true` in the catalog entry of '{dataset}' instead."
                )
            if (
                isinstance(partitions_def, dg.TimeWindowPartitionsDefinition)
                and isinstance(upstream_def, dg.TimeWindowPartitionsDefinition)
                and partitions_def.timezone != upstream_def.timezone
            ):
                raise ValueError(
                    f"{context} across two time zones ({partitions_def.timezone} and {upstream_def.timezone}). "
                    "Give both definitions the same `timezone`."
                )
            return
        if isinstance(mapping, dg.IdentityPartitionMapping):
            if _definition_kind(partitions_def) != _definition_kind(upstream_def):
                raise ValueError(f"{context} with {described}, which needs two definitions of the same kind.")
            if _is_time_window(partitions_def) and partitions_def != upstream_def:
                raise ValueError(
                    f"{context} with {described} between two different time-window definitions. "
                    "Use a TimeWindowPartitionMapping."
                )
        elif isinstance(mapping, dg.StaticPartitionMapping):
            if not (
                isinstance(partitions_def, dg.StaticPartitionsDefinition)
                and isinstance(upstream_def, dg.StaticPartitionsDefinition)
            ):
                raise ValueError(f"{context} with {described}, which needs two static definitions.")
            by_upstream = mapping.downstream_partition_keys_by_upstream_partition_key
            unknown_upstream = [key for key in by_upstream if not upstream_def.has_partition_key(key)]
            downstream_keys = {
                key for value in by_upstream.values() for key in ([value] if isinstance(value, str) else value)
            }
            unknown_downstream = sorted(key for key in downstream_keys if not partitions_def.has_partition_key(key))
            unknown = [f"{_quote(unknown_upstream)} in '{dataset}'"] if unknown_upstream else []
            if unknown_downstream:
                unknown.append(f"{_quote(unknown_downstream)} in the definition of '{name}'")
            if unknown:
                raise ValueError(
                    f"{context} with a StaticPartitionMapping that names keys that do not exist: {', '.join(unknown)}."
                )
        if (
            isinstance(partitions_def, dg.StaticPartitionsDefinition)
            and isinstance(upstream_def, dg.StaticPartitionsDefinition)
            and not upstream.allow_missing_partitions
        ):
            unmapped = [
                key
                for key in partitions_def.get_partition_keys()
                if not resolve_upstream_keys(
                    partitions_def, upstream_def, mapping, [key], current_time=self.current_time
                ).expected
            ]
            if unmapped:
                subject = "keys" if len(unmapped) > 1 else "key"
                verb = "select" if len(unmapped) > 1 else "selects"
                raise ValueError(
                    f"{context}. The {subject} {_quote(unmapped)} {verb} no key of '{dataset}'. Map each key under "
                    f"`partition_mapping`, or set `allow_missing_partitions: true` in the catalog entry of "
                    f"'{dataset}'."
                )

    def tracking_sets(self) -> tuple[frozenset[str], ...]:
        """Return the linked sets that a kedro-mlflow tracking dataset links, in the order of their first node."""
        sets = {
            next(linked_set for linked_set in self.grouping.linked_sets if self.writer[dataset] in linked_set)
            for dataset in sorted(self.read)
            if dataset in self.writer and self.view.is_tracking(dataset)
        }
        return tuple(sorted(sets, key=lambda linked_set: self.order.index(min(linked_set, key=self.order.index))))

    def dataset_assets(self, assets: tuple[AssetPlan, ...]) -> dict[str, AssetPlan]:
        """Return the asset plan that writes each persisted dataset."""
        result: dict[str, AssetPlan] = {}
        for asset in assets:
            for name in asset.nodes:
                for dataset in self.nodes[name].outputs:
                    if self._is_persisted(dataset):
                        result[dataset] = asset
        return result


def plan_partitions(
    pipeline: Pipeline,
    catalog: CatalogProtocol,
    jobs: dict[str, Pipeline],
    translated: Collection[str],
    partition_params: Collection[str] = DEFAULT_PARTITION_PARAMS,
    current_time: datetime | None = None,
    max_keys_per_run: int = DEFAULT_MAX_KEYS_PER_RUN,
    range_nodes: Mapping[str, int | None] | None = None,
) -> PartitionPlan:
    """Group the nodes, check the jobs and assets, and resolve every partitioned read.

    This runs once at load time, before any IO manager, job or asset is built.

    Parameters
    ----------
    pipeline : Pipeline
        Sum of the translated pipelines and of every other registered pipeline
        that Kedro can add to them.
    catalog : CatalogProtocol
        Kedro catalog.
    jobs : dict[str, Pipeline]
        Filtered pipeline of each declared job, by job name.
    translated : Collection[str]
        Names of the translated nodes. Sets that hold none of them raise no error.
    partition_params : Collection[str]
        Names of the project's partition parameters, the key parameter first.
    current_time : datetime or None
        Time at which the static selections are checked. Defaults to now.
    max_keys_per_run : int
        Project default of the maximum number of keys per range run.
    range_nodes : Mapping[str, int or None] or None
        Maximum number of keys per range run of single nodes, by node name. A value of
        `None` takes the project default.

    Returns
    -------
    PartitionPlan
        Groups, job definitions, asset plans and mapping table.

    Raises
    ------
    DatasetError
        If Kedro cannot build the dataset of a catalog entry that a translated node uses.
    ValueError
        If the partition definition or a partition mapping of such an entry cannot be
        built, or if a set, a job, an asset or a mapping cannot run with one partition key,
        or if the graph name of an asset is also the Dagster name of a translated node or
        of a dataset asset that no translated node writes, or if a
        translated node declares a partition parameter that is missing from the Kedro
        parameters, or a start or end parameter in a group with no time window, or if a
        translated node that opts in to range runs runs with no key, runs per key of a
        definition with no time window, or declares the key parameter, or if
        ``range_nodes`` names a node that no registered pipeline holds or that does not
        opt in.
    """
    builder = _PlanBuilder(pipeline, catalog, jobs, set(translated), partition_params, current_time)
    builder.check_parameters()
    range_maxima = builder.range_maxima(max_keys_per_run, range_nodes or {})
    job_partitions = builder.job_partitions()
    merged_sets = builder.merged_sets()
    assets = builder.assets(merged_sets)
    mappings = builder.mappings(merged_sets)
    builder.check_asset_mappings(assets, mappings)
    return PartitionPlan(
        grouping=builder.grouping,
        job_partitions=job_partitions,
        assets=assets,
        dataset_assets=builder.dataset_assets(assets),
        mappings=mappings,
        partition_params=builder.partition_params,
        writers=builder.writer,
        job_nodes={job_name: frozenset(node.name for node in job.nodes) for job_name, job in jobs.items()},
        persisted=frozenset(dataset for dataset in pipeline.datasets() if builder._is_persisted(dataset)),
        tracking_sets=builder.tracking_sets(),
        range_maxima=range_maxima,
    )
