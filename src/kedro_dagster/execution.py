"""Kedro pipeline hooks for Dagster op jobs and asset runs.

Kedro fires ``before_pipeline_run``, ``after_pipeline_run`` and
``on_pipeline_error`` once per pipeline run. For the op jobs that
`kedro_dagster.pipelines.PipelineTranslator` builds, and for the runs of the
assets that `kedro_dagster.nodes.NodeTranslator` builds, these hooks fire in
the Dagster run worker, the process that executes the execution plan:

- `kedro_dagster.execution.with_kedro_hooks` wraps a Dagster executor
  definition so that its executor fires the hooks around the execution of
  the plan.
- `kedro_dagster.execution.execute_in_process` fires the hooks around
  ``JobDefinition.execute_in_process``, which always replaces the job
  executor with Dagster's in-process executor.
- `kedro_dagster.execution.materialize` fires the hooks around the
  in-process run of a selection of assets, as ``dagster.materialize`` runs it.

All three take a `kedro_dagster.execution.KedroRuns` object, which
``KedroProjectTranslator.to_dagster`` returns as
``DagsterCodeLocation.kedro_runs``.

They refuse a run that cannot run, before any hook fires. All three refuse a
run of a partitioned job or asset that has no partition key, and a range run
that its nodes cannot run. The wrapped executor and `materialize` refuse assets
of more than one partition group. The wrapped executor also refuses a
re-execution of part of a set of nodes that a kedro-mlflow tracking dataset
links, and `materialize` a selection that holds part of one asset definition.

All three add the run tag ``kedro_dagster/pipeline_hooks``. The node ops of these
jobs check that tag and fail when it is missing, so that a run never executes
nodes without its pipeline hooks.

The hooks fire inside the run worker. When that process is killed, for
example by the operating system when it runs out of memory, no hook fires,
as with a killed ``kedro run`` process.
"""

import uuid
from collections.abc import Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from logging import getLogger
from typing import TYPE_CHECKING, Any

import dagster as dg
from dagster._core.storage.tags import (
    ASSET_PARTITION_RANGE_END_TAG,
    ASSET_PARTITION_RANGE_START_TAG,
    BACKFILL_ID_TAG,
    PARTITION_NAME_TAG,
)

from kedro_dagster.constants import RANGE_TAG
from kedro_dagster.utils import KEDRO_VERSION, describe_partitions_definition

if TYPE_CHECKING:
    from dagster._core.events import DagsterEvent
    from dagster._core.execution.context.system import PlanOrchestrationContext
    from dagster._core.execution.plan.plan import ExecutionPlan
    from dagster._core.execution.retries import RetryMode
    from dagster._core.execution.step_dependency_config import StepDependencyConfig
    from dagster._utils.error import SerializableErrorInfo
    from kedro.io import CatalogProtocol
    from kedro.pipeline import Pipeline
    from kedro.pipeline.node import Node
    from pluggy import PluginManager

LOGGER = getLogger(__name__)

PIPELINE_HOOKS_TAG = "kedro_dagster/pipeline_hooks"
"""Run tag set when kedro-dagster fired the pipeline hooks of the run."""

PIPELINE_HOOKS_NOT_RUN_MESSAGE = (
    "The Kedro pipeline hooks (`before_pipeline_run`, `after_pipeline_run` and `on_pipeline_error`) "
    "did not run for this Dagster run. kedro-dagster fires them from the executor of the run. "
    "To fix this, wrap the executor passed to `dg.Definitions` with "
    "`kedro_dagster.with_kedro_hooks(executor, dagster_code_location.kedro_runs)` in `definitions.py`, "
    "call `kedro_dagster.execute_in_process(job, dagster_code_location.kedro_runs)` instead of "
    "`job.execute_in_process()`, and call `kedro_dagster.materialize(assets, dagster_code_location.kedro_runs)` "
    "instead of `dagster.materialize()`."
)
"""Error message of a node op that runs without its pipeline hooks."""


@dataclass(frozen=True)
class KedroJob:
    """What the pipeline hooks of a kedro-dagster op job need.

    `kedro_dagster.pipelines.PipelineTranslator` creates one per job it
    builds. The executor wrapper and `kedro_dagster.execution.execute_in_process`
    read it.

    Attributes
    ----------
    kedro_run : ConfigurableResource
        The ``kedro_run`` resource of the job. It holds the run params.
    pipeline : Pipeline
        Kedro pipeline translated into the job.
    hook_manager : PluginManager
        Kedro hook manager.
    catalog : CatalogProtocol
        Kedro data catalog.
    partitions_def : PartitionsDefinition or None
        Partition definition of the job, `None` for a job that runs with no key.
    """

    kedro_run: dg.ConfigurableResource
    pipeline: "Pipeline"
    hook_manager: "PluginManager"
    catalog: "CatalogProtocol"
    partitions_def: dg.PartitionsDefinition | None = None


@dataclass(frozen=True)
class KedroAsset:
    """What the pipeline hooks of a run of a kedro-dagster asset need.

    `kedro_dagster.nodes.NodeTranslator` creates one per graph-backed asset it
    builds.

    Attributes
    ----------
    nodes : tuple[Node, ...]
        Kedro nodes whose ops the asset graph holds.
    keys : tuple[AssetKey, ...]
        Keys of the assets of the graph.
    partitions_def : PartitionsDefinition or None
        Partition definition of the asset, `None` for an asset that runs with no key.
    """

    nodes: tuple["Node", ...]
    keys: tuple[dg.AssetKey, ...]
    partitions_def: dg.PartitionsDefinition | None = None


@dataclass
class KedroRuns:
    """What the pipeline hooks of the runs of one code location need.

    `kedro_dagster.translator.KedroProjectTranslator` creates it and fills the
    data of the project, `kedro_dagster.pipelines.PipelineTranslator` fills
    ``jobs`` and `kedro_dagster.nodes.NodeTranslator` fills ``assets``. It is
    complete when ``KedroProjectTranslator.to_dagster`` returns it as
    ``DagsterCodeLocation.kedro_runs``. `kedro_dagster.execution.with_kedro_hooks`,
    `kedro_dagster.execution.execute_in_process` and
    `kedro_dagster.execution.materialize` read it.

    Attributes
    ----------
    kedro_run : ConfigurableResource or None
        The ``kedro_run`` resource of the code location. Asset runs read their
        run params from it.
    hook_manager : PluginManager or None
        Kedro hook manager.
    catalog : CatalogProtocol or None
        Kedro data catalog.
    pipelines : dict[str, frozenset[str]]
        Node names of each registered Kedro pipeline, in the order of the
        pipeline registry. For each of its nodes, an asset run reports the first
        pipeline other than ``__default__`` that holds the node, or
        ``__default__`` when there is none.
    tracking_sets : tuple[frozenset[str], ...]
        Node names of each set of nodes that a kedro-mlflow tracking dataset links.
    jobs : dict[str, KedroJob]
        Kedro data of each op job, by Dagster job name.
    assets : dict[str, KedroAsset]
        Kedro data of each graph-backed asset, by graph name.
    range_maxima : dict[str, int]
        Maximum number of keys per range run of each node that opts in to range
        runs with the tag ``kedro_dagster.range``, by node name.
    """

    kedro_run: dg.ConfigurableResource | None = None
    hook_manager: "PluginManager | None" = None
    catalog: "CatalogProtocol | None" = None
    pipelines: dict[str, frozenset[str]] = field(default_factory=dict)
    tracking_sets: tuple[frozenset[str], ...] = ()
    jobs: dict[str, KedroJob] = field(default_factory=dict)
    assets: dict[str, KedroAsset] = field(default_factory=dict)
    range_maxima: dict[str, int] = field(default_factory=dict)


def _has_key(tags: Mapping[str, str]) -> bool:
    """Whether a run has the ``dagster/partition`` tag, or both tags of a range of keys."""
    if PARTITION_NAME_TAG in tags:
        return True
    return ASSET_PARTITION_RANGE_START_TAG in tags and ASSET_PARTITION_RANGE_END_TAG in tags


def _missing_key_message(job_name: str, kedro_job: KedroJob, tags: Mapping[str, str]) -> str | None:
    """Return the error of a run of a partitioned job that has no partition key, or `None`."""
    if kedro_job.partitions_def is None or _has_key(tags):
        return None
    return (
        f"Job '{job_name}' runs once per partition key of its partition definition "
        f"({describe_partitions_definition(kedro_job.partitions_def)}), and this run has no partition key. "
        "A partition key is required: launch the job with a partition key, or launch a backfill of its keys."
    )


def _missing_asset_key_message(assets: Sequence[KedroAsset], tags: Mapping[str, str]) -> str | None:
    """Return the error of a run of partitioned assets that has no partition key, or `None`."""
    partitioned = [asset for asset in assets if asset.partitions_def is not None]
    if not partitioned or _has_key(tags):
        return None
    described = "; ".join(
        f"{', '.join(repr(key.to_user_string()) for key in asset.keys)} "
        f"({describe_partitions_definition(asset.partitions_def)})"
        for asset in partitioned
    )
    return (
        f"The assets {described} run once per partition key of their partition definition, and this run has no "
        "partition key. A partition key is required: materialize them with a partition key, or launch a backfill "
        "of their keys."
    )


def is_range_run(tags: Mapping[str, str]) -> bool:
    """Return whether a run covers a range of partition keys.

    Parameters
    ----------
    tags : Mapping[str, str]
        Tags of the Dagster run.

    Returns
    -------
    bool
        `True` when the run has both range tags and no ``dagster/partition`` tag.
    """
    return PARTITION_NAME_TAG not in tags and _has_key(tags)


def _range_definition_message(
    partitions_def: dg.PartitionsDefinition | None, start: str, end: str, names: str
) -> str | None:
    """Return the error of a range that the partition definition of a run cannot hold, or `None`."""
    if partitions_def is None:
        return (
            f"The run covers the keys '{start}' to '{end}', but the nodes {names} run with no partition key, so "
            "they cannot run over a range. Launch the run with no range tags."
        )
    covered = f"The run covers the keys '{start}' to '{end}' of {describe_partitions_definition(partitions_def)}"
    if not isinstance(partitions_def, dg.TimeWindowPartitionsDefinition):
        return (
            f"{covered}, which has no time window. Range runs apply to time-window definitions only, so the nodes "
            f"{names} cannot opt in to them. Launch one run per key."
        )
    invalid = [key for key in dict.fromkeys((start, end)) if not partitions_def.has_partition_key(key)]
    if invalid:
        named = " and ".join(repr(key) for key in invalid)
        verb = "is not a key" if len(invalid) == 1 else "are not keys"
        return f"{covered}, but {named} {verb} of that definition. Give two keys of the definition."
    if not partitions_def.get_partition_keys_in_range(dg.PartitionKeyRange(start, end)):
        return f"{covered}, but the start comes after the end. Give the earlier key as the start."
    return None


def _range_run_message(
    pipeline: "Pipeline",
    partitions_def: dg.PartitionsDefinition | None,
    tags: Mapping[str, str],
    range_maxima: Mapping[str, int],
) -> str | None:
    """Return the error of a range run that its nodes cannot run, or `None`.

    A range run has both range tags and no ``dagster/partition`` tag. It is
    accepted when the nodes run per key of a time-window definition, both tags
    are keys of that definition with the start not after the end, every node
    opts in to range runs, and the range holds at most the smallest maximum of
    the nodes. ``pipeline`` holds the nodes that the run executes.
    """
    if not is_range_run(tags):
        return None
    start, end = tags[ASSET_PARTITION_RANGE_START_TAG], tags[ASSET_PARTITION_RANGE_END_TAG]
    nodes = pipeline.nodes
    names = ", ".join(f"'{node.name}'" for node in nodes)
    message = _range_definition_message(partitions_def, start, end, names)
    if message is not None or partitions_def is None:
        return message
    problems = []
    left_out = [node.name for node in nodes if node.name not in range_maxima]
    if left_out:
        problems.append(
            f"the nodes {', '.join(repr(name) for name in left_out)} do not carry the tag '{RANGE_TAG}', so they "
            "process one key per run"
        )
    maxima = {node.name: range_maxima[node.name] for node in nodes if node.name in range_maxima}
    if maxima:
        count = len(partitions_def.get_partition_keys_in_range(dg.PartitionKeyRange(start, end)))
        smallest = min(maxima.values())
        if count > smallest:
            limiting = next(name for name, value in maxima.items() if value == smallest)
            problems.append(
                f"the range holds {count} keys, and node '{limiting}' processes at most {smallest} keys per run "
                "(`range_runs` in dagster.yml)"
            )
    if not problems:
        return None
    covered = f"The run covers the keys '{start}' to '{end}' of {describe_partitions_definition(partitions_def)}"
    return f"{covered}, and it cannot run as one range run: {'; '.join(problems)}. Launch one run per key, or a shorter range."


def _partial_tracking_set_message(tracking_sets: Iterable[frozenset[str]], executed: Iterable[str]) -> str | None:
    """Return the error of a re-execution that runs part of a set linked by an MLflow dataset, or `None`.

    A kedro-mlflow tracking dataset can only be read in the run that wrote it,
    and a re-execution opens a new MLflow run, so such a set re-executes whole.
    ``executed`` holds the names of the nodes that the re-execution runs.
    """
    names = set(executed)
    for tracking_set in tracking_sets:
        inside = sorted(tracking_set & names)
        if inside and not tracking_set <= names:
            outside = sorted(tracking_set - names)
            return (
                f"This re-execution runs {', '.join(map(repr, inside))} but not {', '.join(map(repr, outside))}, "
                f"of the nodes {', '.join(map(repr, sorted(tracking_set)))} that a kedro-mlflow tracking dataset "
                "links. That dataset can only be read in the run that wrote it, and a re-execution opens a new "
                "MLflow run. Re-execute the whole run, with every step."
            )
    return None


def _executed_nodes(pipeline: "Pipeline", op_names: Iterable[str] | None) -> "Pipeline":
    """Return the nodes of a job pipeline whose ops a run executes.

    ``None`` means every op of the job.
    """
    from kedro.pipeline import Pipeline

    from kedro_dagster.utils import format_node_name

    if op_names is None:
        return pipeline
    names = set(op_names)
    return Pipeline([node for node in pipeline.nodes if format_node_name(node.name) in names])


def _selected_assets(kedro_runs: KedroRuns, step_keys: Iterable[str]) -> dict[str, list["Node"]]:
    """Return the Kedro nodes of the steps of a run, by the graph name of their asset.

    A step inside a graph-backed asset has the key ``<graph>.<op>``. Steps of
    other assets, such as a hand-written ``@dg.asset``, are left out.
    """
    from kedro_dagster.utils import format_node_name

    selected: dict[str, list[Node]] = {}
    for step_key in step_keys:
        graph_name, _, op_name = step_key.partition(".")
        asset = kedro_runs.assets.get(graph_name)
        if asset is None or not op_name:
            continue
        for node in asset.nodes:
            if format_node_name(node.name) == op_name:
                selected.setdefault(graph_name, []).append(node)
    return selected


def _asset_run_params(kedro_runs: KedroRuns, nodes: Sequence["Node"]) -> dict[str, Any]:
    """Return the pipeline names and the node names of an asset run.

    Each node reports the first registered pipeline other than ``__default__``
    that holds it, in the order of the registry, or ``__default__`` when there
    is none. Each pipeline is listed once, in the order of the registry.
    """
    reported: set[str] = set()
    for node in nodes:
        holding = [name for name, names in kedro_runs.pipelines.items() if name != "__default__" and node.name in names]
        reported.add(holding[0] if holding else "__default__")
    pipeline_names = [name for name in kedro_runs.pipelines if name in reported]
    pipeline_names += sorted(reported - set(pipeline_names))
    return {"pipeline_name": pipeline_names, "node_names": [node.name for node in nodes]}


def _tag_run_params(tags: Mapping[str, str]) -> dict[str, str | None]:
    """Return the run params entries that are read from the tags of a run.

    A run with the ``dagster/partition`` tag gets its key. A run with no such
    tag and both tags of a range gets the first and the last key of the range.
    A run of a backfill gets the id of the backfill from its ``dagster/backfill``
    tag.
    """
    partition_key = tags.get(PARTITION_NAME_TAG)
    range_start = tags.get(ASSET_PARTITION_RANGE_START_TAG)
    range_end = tags.get(ASSET_PARTITION_RANGE_END_TAG)
    is_range = partition_key is None and range_start is not None and range_end is not None
    return {
        "partition_key": partition_key,
        "partition_range_start": range_start if is_range else None,
        "partition_range_end": range_end if is_range else None,
        "dagster_backfill_id": tags.get(BACKFILL_ID_TAG),
    }


def _describe_keys(keys: Iterable[dg.AssetKey]) -> str:
    """Join asset keys as quoted strings, in sorted order."""
    return ", ".join(repr(key.to_user_string()) for key in sorted(keys, key=lambda key: key.to_user_string()))


def _partial_selection_message(kedro_runs: KedroRuns, selected: set[dg.AssetKey]) -> str | None:
    """Return the error of a selection that holds part of one asset definition, or `None`."""
    for graph_name, asset in kedro_runs.assets.items():
        chosen = selected & set(asset.keys)
        left_out = set(asset.keys) - selected
        if chosen and left_out:
            return (
                f"The asset definition '{graph_name}' runs its nodes together, and the selection holds only part of "
                f"its assets: {_describe_keys(chosen)} is selected and {_describe_keys(left_out)} is left out. "
                f"Select every asset of '{graph_name}'."
            )
    return None


def _group_label(partitions_def: dg.PartitionsDefinition | None) -> str:
    """Return the label of a partition group: its definition, or `no partition key`."""
    return describe_partitions_definition(partitions_def) if partitions_def is not None else "no partition key"


def _mixed_groups_message(
    selected: set[dg.AssetKey],
    partitions_defs: Mapping[dg.AssetKey, dg.PartitionsDefinition | None],
    parents: Mapping[dg.AssetKey, set[dg.AssetKey]],
) -> str | None:
    """Return the error of a selection whose assets belong to more than one partition group, or `None`.

    Parameters
    ----------
    selected : set[AssetKey]
        Keys of the selected assets.
    partitions_defs : Mapping[AssetKey, PartitionsDefinition or None]
        Partition definition of each selected asset.
    parents : Mapping[AssetKey, set[AssetKey]]
        Parent keys of each selected asset.
    """
    groups: list[tuple[dg.PartitionsDefinition | None, set[dg.AssetKey]]] = []
    for key in sorted(selected, key=lambda key: key.to_user_string()):
        partitions_def = partitions_defs.get(key)
        group = next((members for definition, members in groups if definition == partitions_def), None)
        if group is None:
            groups.append((partitions_def, {key}))
        else:
            group.add(key)
    if len(groups) < 2:
        return None
    described = "; ".join(f"{_group_label(definition)}: {_describe_keys(members)}" for definition, members in groups)
    roots = {key for key in selected if not (parents.get(key, set()) & selected)}
    root_groups = {_group_label(partitions_defs.get(key)) for key in roots}
    advice = (
        "Launch the selection as one asset backfill, which runs each group in its own runs."
        if len(root_groups) == 1
        else "Launch one asset backfill per group."
    )
    return (
        f"The selection holds assets of more than one partition group, which cannot run in one run ({described}). "
        f"{advice}"
    )


def _with_pipeline_names(run_params: dict[str, Any]) -> dict[str, Any]:
    """Give the pipeline name entry the key that the installed Kedro uses.

    Kedro 1.2 replaced the string ``pipeline_name`` of the run params with the
    list ``pipeline_names``. The entry keeps its position. The ``pipeline_name``
    entry of an asset run is a list: Kedro 1.0 and 1.1 get its names joined
    with ``+``.
    """
    result: dict[str, Any] = {}
    for key, value in run_params.items():
        if key != "pipeline_name":
            result[key] = value
        elif KEDRO_VERSION < (1, 2, 0):
            result[key] = "+".join(value) if isinstance(value, list) else value
        else:
            result["pipeline_names"] = value if isinstance(value, list) else [value]
    return result


def _error_info_to_exception(error_info: "SerializableErrorInfo") -> Exception:
    """Rebuild an exception from a serialized Dagster error.

    Dagster stores the class name and the formatted message of the error, not
    the exception object.

    Parameters
    ----------
    error_info : SerializableErrorInfo
        Serialized error taken from a Dagster failure event.

    Returns
    -------
    Exception
        Exception whose type has the name of the original class and whose
        message is the original message. The serialized cause, if any, is
        rebuilt the same way and set as ``__cause__``.
    """
    cls_name = error_info.cls_name or "Exception"
    # The serialized message has the form "module.ClassName: message\n".
    message = error_info.message.split(f"{cls_name}: ", 1)[-1].strip()
    error: Exception = type(cls_name, (Exception,), {})(message)
    if error_info.cause is not None:
        error.__cause__ = _error_info_to_exception(error_info.cause)
    return error


def _step_failure_to_exception(event: "DagsterEvent") -> Exception:
    """Rebuild the user error of a step failure event.

    Parameters
    ----------
    event : DagsterEvent
        Step failure event.

    Returns
    -------
    Exception
        The error raised in the step. Dagster wraps errors raised in user code,
        so the cause is used when there is one.
    """
    error_info = event.step_failure_data.error
    if error_info is None:
        return RuntimeError(event.message or "A step of the Dagster run failed.")
    return _error_info_to_exception(error_info.cause if error_info.cause is not None else error_info)


class _KedroPipelineHooks:
    """Fire the pipeline hooks of one run of a kedro-dagster op job or of kedro-dagster assets.

    Parameters
    ----------
    kedro_run : ConfigurableResource
        ``kedro_run`` resource of the run: the one of the job, the one passed to
        `kedro_dagster.execution.execute_in_process`, or for an asset run the one of
        the code location.
    pipeline : Pipeline
        Kedro pipeline of the run: the pipeline of the job, or for an asset run the
        pipeline of the selected nodes.
    hook_manager : PluginManager
        Kedro hook manager.
    catalog : CatalogProtocol
        Kedro data catalog.
    run_config : Mapping[str, Any] or None
        Run config of the Dagster run. A ``resources.kedro_run`` entry
        overrides the run params, as it does for the ``kedro_run`` resource
        inside the run.
    dagster_run_id : str
        Id of the Dagster run. It is added to the run params as
        ``dagster_run_id``. kedro-mlflow sets each run param as a tag of the
        MLflow run, and the dagster-mlflow resource looks for an MLflow run
        with this tag, so step processes log to the run that kedro-mlflow
        opened.
    tags : Mapping[str, str]
        Tags of the Dagster run. The partition key, the range of keys and the
        backfill id of the run params are read from them.
    run_param_overrides : Mapping[str, Any] or None, optional
        Run params that replace those of the ``kedro_run`` resource: the
        pipeline names and the node names of an asset run.
    """

    def __init__(
        self,
        kedro_run: dg.ConfigurableResource,
        pipeline: "Pipeline",
        hook_manager: "PluginManager",
        catalog: "CatalogProtocol",
        run_config: Mapping[str, Any] | None,
        dagster_run_id: str,
        tags: Mapping[str, str],
        run_param_overrides: Mapping[str, Any] | None = None,
    ) -> None:
        self._pipeline = pipeline
        self._hook_manager = hook_manager
        self._catalog = catalog
        self._dagster_run_id = dagster_run_id
        self._tag_params = _tag_run_params(tags)
        self._overrides = dict(run_param_overrides or {})
        self._failure: BaseException | None = None
        kedro_run_config = (run_config or {}).get("resources", {}).get("kedro_run")
        resource_config = {"kedro_run": kedro_run_config} if kedro_run_config is not None else None
        with dg.build_resources({"kedro_run": kedro_run}, resource_config=resource_config) as resources:
            self._kedro_run = resources.kedro_run

    @property
    def run_params(self) -> dict[str, Any]:
        """Run params of the ``kedro_run`` resource, with the partition entries and the Dagster ids."""
        return {
            **_with_pipeline_names({**self._kedro_run.run_params, **self._overrides}),
            **self._tag_params,
            "dagster_run_id": self._dagster_run_id,
        }

    def before_pipeline_run(self) -> None:
        """Fire ``after_context_created``, ``after_catalog_created`` and ``before_pipeline_run``."""
        self._kedro_run.after_context_created_hook()
        self._kedro_run.after_catalog_created_hook()
        self._hook_manager.hook.before_pipeline_run(
            run_params=self.run_params,
            pipeline=self._pipeline,
            catalog=self._catalog,
        )

    def after_pipeline_run(self) -> None:
        """Fire ``after_pipeline_run``."""
        # Kedro passes the pipeline's free outputs as `run_result`. A Dagster job does not
        # return them, so the hook receives an empty dictionary.
        self._hook_manager.hook.after_pipeline_run(
            run_params=self.run_params,
            run_result={},
            pipeline=self._pipeline,
            catalog=self._catalog,
        )

    def on_pipeline_error(self, error: BaseException) -> None:
        """Fire ``on_pipeline_error``.

        Parameters
        ----------
        error : BaseException
            Error that made the run fail.
        """
        self._hook_manager.hook.on_pipeline_error(
            error=error,
            run_params=self.run_params,
            pipeline=self._pipeline,
            catalog=self._catalog,
        )

    def record_failure(self, error: BaseException) -> None:
        """Record the error of a failed step. Only the first error is kept.

        Parameters
        ----------
        error : BaseException
            Error of the failed step.
        """
        if self._failure is None:
            self._failure = error

    @contextmanager
    def around_run(self) -> Generator[None, None, None]:
        """Fire the pipeline hooks around the execution of a run.

        ``before_pipeline_run`` fires on entry. When the block raises,
        ``on_pipeline_error`` fires with that error and the error propagates.
        Otherwise ``on_pipeline_error`` fires with the first error passed to
        `record_failure`, or ``after_pipeline_run`` fires when there is none.

        Yields
        ------
        None
            Control to the block that executes the run.
        """
        self.before_pipeline_run()
        try:
            yield
        except BaseException as exc:
            # Includes GeneratorExit when the run is terminated.
            self.on_pipeline_error(exc)
            raise
        if self._failure is not None:
            self.on_pipeline_error(self._failure)
        else:
            self.after_pipeline_run()

    def execute_in_process(
        self, job: dg.JobDefinition, run_id: str, tags: Mapping[str, str] | None, execute_kwargs: Mapping[str, Any]
    ) -> dg.ExecuteInProcessResult:
        """Execute a job in process with the pipeline hooks around it.

        The run carries the run tag ``kedro_dagster/pipeline_hooks``. The first
        failed step, or the failed run when no step failed, is recorded so that
        ``on_pipeline_error`` fires with it.

        Parameters
        ----------
        job : JobDefinition
            Job to execute.
        run_id : str
            Id of the Dagster run.
        tags : Mapping[str, str] or None
            Tags of the run, without the run tag.
        execute_kwargs : Mapping[str, Any]
            Other arguments of ``JobDefinition.execute_in_process``.

        Returns
        -------
        ExecuteInProcessResult
            Result of the run.
        """
        with self.around_run():
            result = job.execute_in_process(
                run_id=run_id, tags={**(tags or {}), PIPELINE_HOOKS_TAG: "true"}, **execute_kwargs
            )
            if not result.success:
                step_failure = next((event for event in result.all_events if event.is_step_failure), None)
                if step_failure is not None:
                    self.record_failure(_step_failure_to_exception(step_failure))
                else:
                    self.record_failure(RuntimeError(f"The Dagster run {result.run_id} failed."))
        return result


def _asset_run_hooks(
    kedro_runs: KedroRuns,
    selected: Mapping[str, Sequence["Node"]],
    run_config: Mapping[str, Any] | None,
    dagster_run_id: str,
    tags: Mapping[str, str],
) -> _KedroPipelineHooks:
    """Return the pipeline hooks of a run of kedro-dagster assets.

    Raises
    ------
    ValueError
        If the selection holds a partitioned asset and the run has no partition key,
        or if the run is a range run that its nodes cannot run.
    """
    from kedro.pipeline import Pipeline

    assets = [kedro_runs.assets[name] for name in selected]
    pipeline = Pipeline([node for graph_nodes in selected.values() for node in graph_nodes])
    message = _missing_asset_key_message(assets, tags) or _range_run_message(
        pipeline,
        next((asset.partitions_def for asset in assets if asset.partitions_def is not None), None),
        tags,
        kedro_runs.range_maxima,
    )
    if message is not None:
        raise ValueError(message)
    if kedro_runs.kedro_run is None or kedro_runs.hook_manager is None or kedro_runs.catalog is None:
        raise ValueError("The KedroRuns object has no `kedro_run`, `hook_manager` or `catalog` for asset runs.")
    # The nodes of a pipeline are in topological order.
    nodes = pipeline.nodes
    return _KedroPipelineHooks(
        kedro_runs.kedro_run,
        pipeline,
        kedro_runs.hook_manager,
        kedro_runs.catalog,
        run_config,
        dagster_run_id,
        tags,
        run_param_overrides=_asset_run_params(kedro_runs, nodes),
    )


class _KedroPipelineHooksExecutor(dg.Executor):
    """Executor that fires the Kedro pipeline hooks around another executor.

    Parameters
    ----------
    inner : Executor
        Executor that executes the plan.
    kedro_runs : KedroRuns
        Kedro data of the jobs and assets of the code location.
    """

    def __init__(self, inner: dg.Executor, kedro_runs: KedroRuns) -> None:
        self._inner = inner
        self._kedro_runs = kedro_runs

    @property
    def retries(self) -> "RetryMode":
        """Retry mode of the inner executor."""
        return self._inner.retries

    @property
    def step_dependency_config(self) -> "StepDependencyConfig":
        """Step dependency settings of the inner executor.

        Dagster 1.10 has no such setting and never reads this property.
        """
        return self._inner.step_dependency_config

    def execute(
        self, plan_context: "PlanOrchestrationContext", execution_plan: "ExecutionPlan"
    ) -> Iterator["DagsterEvent"]:
        """Execute the plan with the inner executor and fire the pipeline hooks once.

        A run of a job of ``kedro_runs.jobs`` fires the hooks of the job. Any
        other run fires the hooks of the Kedro nodes of its steps that belong
        to an asset of ``kedro_runs.assets``. A run with no such step, such as
        a run of hand-written assets only, is executed by the inner executor
        without hooks.

        The run fails before any hook fires when the job has no partition key
        and needs one, when the selected assets belong to more than one
        partition group, or when the run is a range run that its nodes cannot
        run. An asset backfill runs such a selection, each group in its own
        runs. A range run is accepted when the nodes it executes run per key
        of a time-window definition, both range tags are keys of that
        definition with the start not after the end, every node it executes
        carries the tag ``kedro_dagster.range``, and the range holds at most
        the smallest maximum of these nodes. A re-execution fails in the same
        way when it runs some but not all nodes of a set that a kedro-mlflow
        tracking dataset links.

        Parameters
        ----------
        plan_context : PlanOrchestrationContext
            Orchestration context of the run.
        execution_plan : ExecutionPlan
            Plan to execute.

        Yields
        ------
        DagsterEvent
            Events of the inner executor.
        """
        dagster_run = plan_context.dagster_run
        kedro_job = self._kedro_runs.jobs.get(dagster_run.job_name)
        if kedro_job is not None:
            message = _missing_key_message(dagster_run.job_name, kedro_job, dagster_run.tags)
            if message is None and is_range_run(dagster_run.tags):
                message = _range_run_message(
                    _executed_nodes(kedro_job.pipeline, execution_plan.step_keys_to_execute),
                    kedro_job.partitions_def,
                    dagster_run.tags,
                    self._kedro_runs.range_maxima,
                )
            # A re-execution has a parent run, with or without the `dagster/parent_run_id` tag.
            if message is None and dagster_run.parent_run_id is not None:
                executed = _executed_nodes(kedro_job.pipeline, execution_plan.step_keys_to_execute)
                message = _partial_tracking_set_message(
                    self._kedro_runs.tracking_sets, (node.name for node in executed.nodes)
                )
            if message is not None:
                # Fails the run before any hook fires.
                raise ValueError(message)
            hooks = _KedroPipelineHooks(
                kedro_job.kedro_run,
                kedro_job.pipeline,
                kedro_job.hook_manager,
                kedro_job.catalog,
                dagster_run.run_config,
                dagster_run.run_id,
                dagster_run.tags,
            )
        else:
            selected = _selected_assets(self._kedro_runs, execution_plan.step_keys_to_execute)
            if not selected:
                yield from self._inner.execute(plan_context, execution_plan)
                return
            # The asset layer of the run's job holds the selected assets only.
            asset_layer = plan_context.job.get_definition().asset_layer
            keys = set(asset_layer.executable_asset_keys)
            asset_graph = asset_layer.asset_graph
            message = _mixed_groups_message(
                keys,
                {key: asset_graph.get(key).partitions_def for key in keys},
                {key: set(asset_graph.get(key).parent_keys) for key in keys},
            )
            if message is None and dagster_run.parent_run_id is not None:
                # A node left out of every asset graph never runs in an asset run.
                in_assets = {node.name for asset in self._kedro_runs.assets.values() for node in asset.nodes}
                message = _partial_tracking_set_message(
                    (tracking_set & in_assets for tracking_set in self._kedro_runs.tracking_sets),
                    (node.name for nodes in selected.values() for node in nodes),
                )
            if message is not None:
                # Fails the run before any hook fires.
                raise ValueError(message)
            # Raises before any hook fires when the run cannot run.
            hooks = _asset_run_hooks(
                self._kedro_runs, selected, dagster_run.run_config, dagster_run.run_id, dagster_run.tags
            )

        with hooks.around_run():
            plan_context.instance.add_run_tags(dagster_run.run_id, {PIPELINE_HOOKS_TAG: "true"})
            for event in self._inner.execute(plan_context, execution_plan):
                if event.is_step_failure:
                    hooks.record_failure(_step_failure_to_exception(event))
                yield event


class _KedroPipelineHooksExecutorDefinition(dg.ExecutorDefinition):
    """Executor definition returned by `kedro_dagster.execution.with_kedro_hooks`."""


def with_kedro_hooks(executor_def: dg.ExecutorDefinition, kedro_runs: KedroRuns) -> dg.ExecutorDefinition:
    """Wrap a Dagster executor definition so that it fires the Kedro pipeline hooks.

    For each run of a job of ``kedro_runs.jobs``, and for each run that
    materializes assets of ``kedro_runs.assets``, the wrapped executor fires
    ``before_pipeline_run`` before the plan executes, then
    ``after_pipeline_run`` when every step succeeded or ``on_pipeline_error``
    when a step failed. The hooks fire once per run, in the run worker
    process. An asset run reports the selected Kedro nodes in the
    ``node_names`` run param. Its pipeline name entry holds, for each of these
    nodes, the first registered pipeline other than ``__default__`` that holds
    the node, or ``__default__`` when there is none. Runs of other jobs and assets run without these
    hooks. A run fails before any hook fires when it needs a partition key
    and has none, when its assets belong to more than one partition group, or
    when it is a range run that its nodes cannot run: nodes that run with no
    key, a definition with no time window, range tags that are not two keys
    of the definition in order, a node of the run that does not opt in, or a
    range that holds more keys than the smallest maximum of its nodes. A
    re-execution also fails before any hook fires when it runs some but not
    all nodes of a set that a kedro-mlflow tracking dataset links, because
    that dataset can only be read in the run that wrote it.

    Jobs with an executor in ``dagster.yml`` get a wrapped executor at
    translation time. Jobs without one use the executor passed to
    ``dg.Definitions``, which must be wrapped with this function.

    Parameters
    ----------
    executor_def : ExecutorDefinition
        Executor definition to wrap. Settings applied with ``.configured()``
        are kept.
    kedro_runs : KedroRuns
        Kedro data of the code location, usually
        ``DagsterCodeLocation.kedro_runs``. The executor reads it when a run
        starts, so jobs and assets added to it after wrapping are seen.

    Returns
    -------
    ExecutorDefinition
        Executor definition with the same name, config schema and
        requirements. Wrapping it again returns it unchanged, with its
        first ``KedroRuns`` object.

    Raises
    ------
    ValueError
        If ``executor_def`` has no executor creation function.

    See Also
    --------
    `kedro_dagster.execution.execute_in_process` :
        Fires the same hooks for in-process execution.

    Examples
    --------
    >>> import dagster as dg
    >>> from kedro_dagster import KedroRuns, with_kedro_hooks
    >>> executor = with_kedro_hooks(dg.multiprocess_executor.configured({"max_concurrent": 2}), KedroRuns())
    >>> executor.name
    'multiprocess'
    >>> with_kedro_hooks(executor, KedroRuns()) is executor
    True
    """
    if isinstance(executor_def, _KedroPipelineHooksExecutorDefinition):
        return executor_def

    inner_creation_fn = executor_def.executor_creation_fn
    if inner_creation_fn is None:
        raise ValueError(
            f"Executor '{executor_def.name}' has no executor creation function, so kedro-dagster cannot wrap it."
        )

    def executor_creation_fn(init_context: dg.InitExecutorContext) -> dg.Executor:
        """Create the inner executor and wrap it so that it fires the pipeline hooks."""
        inner = inner_creation_fn(init_context)
        # `.configured()` on a wrapped definition returns a plain ExecutorDefinition
        # whose executor already fires the hooks. Do not wrap that executor twice.
        if isinstance(inner, _KedroPipelineHooksExecutor):
            return inner
        return _KedroPipelineHooksExecutor(inner, kedro_runs)

    return _KedroPipelineHooksExecutorDefinition(
        name=executor_def.name,
        # Reusing the schema object keeps the settings of `.configured()`. Dagster accepts
        # a schema object here at runtime, but its type annotation does not list it.
        config_schema=executor_def.config_schema,  # ty: ignore[invalid-argument-type]
        requirements=executor_def.get_requirements,
        executor_creation_fn=executor_creation_fn,
        description=executor_def.description,
    )


def execute_in_process(
    job: dg.JobDefinition,
    kedro_runs: KedroRuns,
    *,
    run_config: Mapping[str, Any] | dg.RunConfig | None = None,
    instance: dg.DagsterInstance | None = None,
    partition_key: str | None = None,
    raise_on_error: bool = True,
    op_selection: list[str] | None = None,
    asset_selection: Sequence[dg.AssetKey] | None = None,
    run_id: str | None = None,
    input_values: Mapping[str, Any] | None = None,
    tags: Mapping[str, str] | None = None,
    resources: Mapping[str, object] | None = None,
) -> dg.ExecuteInProcessResult:
    """Execute a job in process and fire the Kedro pipeline hooks.

    ``JobDefinition.execute_in_process`` always uses Dagster's in-process
    executor, so an executor wrapped with
    `kedro_dagster.execution.with_kedro_hooks` does not run there. This
    function fires the same hooks around it: ``before_pipeline_run`` before
    the run, then ``after_pipeline_run`` on success or ``on_pipeline_error``
    on failure. Jobs that are not in ``kedro_runs.jobs`` are executed without
    hooks.

    A partitioned job needs a partition key. Without one, the call raises
    before Dagster creates a run, whatever ``raise_on_error`` says, and no
    hook fires. The call raises in the same way for a range run, given by the
    range tags in ``tags``, that the selected nodes of the job cannot run: a
    job with no partition definition or with one that has no time window,
    range tags that are not two keys of the definition in order, a selected
    node that does not opt in, or a range that holds more keys than the
    smallest maximum of the selected nodes.

    Parameters
    ----------
    job : JobDefinition
        Job to execute.
    kedro_runs : KedroRuns
        Kedro data of the code location, usually
        ``DagsterCodeLocation.kedro_runs``.
    run_config : Mapping[str, Any] or RunConfig or None, optional
        Run config of the run.
    instance : DagsterInstance or None, optional
        Dagster instance. An ephemeral instance is used when omitted.
    partition_key : str or None, optional
        Partition key of the run.
    raise_on_error : bool, optional
        Whether to raise the error of a failed run. ``on_pipeline_error``
        fires either way.
    op_selection : list[str] or None, optional
        Ops to execute.
    asset_selection : Sequence[AssetKey] or None, optional
        Assets to execute.
    run_id : str or None, optional
        ID of the run. Generated when omitted.
    input_values : Mapping[str, Any] or None, optional
        Values of the job inputs.
    tags : Mapping[str, str] or None, optional
        Tags of the run.
    resources : Mapping[str, object] or None, optional
        Resources that override those of the job.

    Returns
    -------
    ExecuteInProcessResult
        Result of the run.

    Raises
    ------
    ValueError
        If the job is partitioned and neither ``partition_key`` nor the range
        tags in ``tags`` give the run a key, or if the range run cannot run.

    See Also
    --------
    `kedro_dagster.execution.with_kedro_hooks` :
        Fires the same hooks from the executor of a run.
    """
    execute_kwargs: dict[str, Any] = {
        "run_config": run_config,
        "instance": instance,
        "partition_key": partition_key,
        "raise_on_error": raise_on_error,
        "op_selection": op_selection,
        "asset_selection": asset_selection,
        "input_values": input_values,
        "resources": resources,
    }

    kedro_job = kedro_runs.jobs.get(job.name)
    if kedro_job is None:
        return job.execute_in_process(run_id=run_id, tags=tags, **execute_kwargs)

    run_tags = {**(tags or {}), **({PARTITION_NAME_TAG: partition_key} if partition_key is not None else {})}
    message = _missing_key_message(job.name, kedro_job, run_tags)
    if message is None and is_range_run(run_tags):
        op_names = None if op_selection is None else job.get_subset(op_selection=op_selection).graph.node_names()
        message = _range_run_message(
            _executed_nodes(kedro_job.pipeline, op_names), kedro_job.partitions_def, run_tags, kedro_runs.range_maxima
        )
    if message is not None:
        raise ValueError(message)

    run_config_dict = run_config.to_config_dict() if isinstance(run_config, dg.RunConfig) else run_config
    run_id = run_id or str(uuid.uuid4())
    kedro_run = (resources or {}).get("kedro_run")
    hooks = _KedroPipelineHooks(
        kedro_run if kedro_run is not None else kedro_job.kedro_run,
        kedro_job.pipeline,
        kedro_job.hook_manager,
        kedro_job.catalog,
        run_config_dict,
        run_id,
        run_tags,
    )
    return hooks.execute_in_process(job, run_id, tags, execute_kwargs)


EPHEMERAL_ASSET_JOB = "__kedro_dagster_ephemeral_asset_job__"


def materialize(
    assets: Sequence[dg.AssetsDefinition | dg.AssetSpec],
    kedro_runs: KedroRuns,
    *,
    run_config: Mapping[str, Any] | dg.RunConfig | None = None,
    instance: dg.DagsterInstance | None = None,
    resources: Mapping[str, object] | None = None,
    partition_key: str | None = None,
    raise_on_error: bool = True,
    tags: Mapping[str, str] | None = None,
    selection: Any = None,
    run_id: str | None = None,
) -> dg.ExecuteInProcessResult:
    """Materialize assets in process and fire the Kedro pipeline hooks.

    ``dagster.materialize`` always uses Dagster's in-process executor, so an
    executor wrapped with `kedro_dagster.execution.with_kedro_hooks` does not
    run there. This function runs the same selection in process and fires the
    same hooks around it as the wrapped executor does for an asset run:
    ``before_pipeline_run`` with the selected Kedro nodes, then
    ``after_pipeline_run`` on success or ``on_pipeline_error`` on failure. A
    selection with no asset of ``kedro_runs.assets`` runs without hooks.

    The call raises before Dagster creates a run, whatever ``raise_on_error``
    says, and no hook fires, when the selection holds part of one asset
    definition, when it holds assets of more than one partition group, or
    when it holds a partitioned asset and neither ``partition_key`` nor the
    range tags in ``tags`` give the run a key, or when the range tags give a
    range run that the selected nodes cannot run: unpartitioned assets, a
    definition with no time window, range tags that are not two keys of the
    definition in order, a selected node that does not opt in, or a range
    that holds more keys than the smallest maximum of the selected nodes.

    Parameters
    ----------
    assets : Sequence[AssetsDefinition or AssetSpec]
        Assets to load, as for ``dagster.materialize``.
    kedro_runs : KedroRuns
        Kedro data of the code location, usually
        ``DagsterCodeLocation.kedro_runs``.
    run_config : Mapping[str, Any] or RunConfig or None, optional
        Run config of the run.
    instance : DagsterInstance or None, optional
        Dagster instance. An ephemeral instance is used when omitted.
    resources : Mapping[str, object] or None, optional
        Resources of the run. The pipeline hooks read their run params from
        ``kedro_runs.kedro_run``, not from a ``kedro_run`` given here.
    partition_key : str or None, optional
        Partition key of the run.
    raise_on_error : bool, optional
        Whether to raise the error of a failed run. ``on_pipeline_error``
        fires either way.
    tags : Mapping[str, str] or None, optional
        Tags of the run.
    selection : CoercibleToAssetSelection or None, optional
        Assets to materialize. Every asset of ``assets`` that can be
        materialized when omitted.
    run_id : str or None, optional
        ID of the run. Generated when omitted.

    Returns
    -------
    ExecuteInProcessResult
        Result of the run.

    Raises
    ------
    ValueError
        If the selection cannot run in one run, as described above.

    See Also
    --------
    `kedro_dagster.execution.execute_in_process` :
        Fires the same hooks for a job.
    `kedro_dagster.execution.with_kedro_hooks` :
        Fires the same hooks from the executor of a run.
    """
    defs = dg.Definitions(assets=assets, resources=resources)
    asset_graph = defs.resolve_asset_graph()
    if selection is None:
        selected = {key for key in asset_graph.get_all_asset_keys() if asset_graph.get(key).is_executable}
        selection = list(selected)
    else:
        selected = set(dg.AssetSelection.from_coercible(selection).resolve(asset_graph))

    kedro_graphs = {
        graph_name: list(asset.nodes) for graph_name, asset in kedro_runs.assets.items() if selected & set(asset.keys)
    }
    run_tags = {**(tags or {}), **({PARTITION_NAME_TAG: partition_key} if partition_key is not None else {})}
    run_id = run_id or str(uuid.uuid4())
    if kedro_graphs:
        message = _partial_selection_message(kedro_runs, selected) or _mixed_groups_message(
            selected,
            {key: asset_graph.get(key).partitions_def for key in selected},
            {key: set(asset_graph.get(key).parent_keys) for key in selected},
        )
        if message is not None:
            raise ValueError(message)
        run_config_dict = run_config.to_config_dict() if isinstance(run_config, dg.RunConfig) else run_config
        # Raises when a partitioned asset has no key.
        hooks = _asset_run_hooks(kedro_runs, kedro_graphs, run_config_dict, run_id, run_tags)

    job_defs = dg.Definitions(
        jobs=[dg.define_asset_job(name=EPHEMERAL_ASSET_JOB, selection=selection)],
        assets=assets,
        resources=resources,
    )
    job = job_defs.resolve_job_def(EPHEMERAL_ASSET_JOB)
    execute_kwargs: dict[str, Any] = {
        "run_config": run_config,
        "instance": instance,
        "partition_key": partition_key,
        "raise_on_error": raise_on_error,
    }
    if not kedro_graphs:
        return job.execute_in_process(run_id=run_id, tags=tags, **execute_kwargs)

    return hooks.execute_in_process(job, run_id, tags, execute_kwargs)


def check_pipeline_hooks_ran(context: dg.OpExecutionContext) -> None:
    """Fail a node op whose run did not fire the Kedro pipeline hooks.

    The tag is read from the instance and not from ``context.run``: the
    executor adds it after the run record that ``context.run`` holds was
    loaded.

    This is a check against a missing executor wrapper, not a security
    control: anyone who can launch a run can also set the tag.

    Parameters
    ----------
    context : OpExecutionContext
        Context of the node op.

    Raises
    ------
    RuntimeError
        If the run record is not found or has no `PIPELINE_HOOKS_TAG` tag.
    """
    dagster_run = context.instance.get_run_by_id(context.run_id)
    if dagster_run is None or PIPELINE_HOOKS_TAG not in dagster_run.tags:
        raise RuntimeError(PIPELINE_HOOKS_NOT_RUN_MESSAGE)
