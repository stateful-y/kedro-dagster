"""Translation of Kedro nodes to Dagster ops and assets.

This module provides the `kedro_dagster.nodes.NodeTranslator`
which is responsible for turning Kedro nodes into Dagster runtime primitives:

- Ops that can be composed in a Dagster graph-based job
- Graph-backed assets, one per linked set of nodes, whose outputs are the
  persisted datasets that the set writes

It also applies the load-time partition plan and coordinates Kedro hooks around
node execution so that existing Kedro projects behave the same when executed
via Dagster.
"""

from functools import cached_property
from logging import getLogger
from typing import TYPE_CHECKING, Any

import dagster as dg
from kedro.io import MemoryDataset
from kedro.pipeline import Pipeline
from pydantic import BaseModel, ConfigDict

from kedro_dagster._partitions import partition_param_values, plan_partitions, replace_partition_params
from kedro_dagster.catalog import KEDRO_MEMORY_IO_MANAGER_KEY
from kedro_dagster.constants import NOTHING_OUTPUT
from kedro_dagster.datasets.partitioned_dataset import DagsterPartitionedDataset
from kedro_dagster.execution import KedroAsset, KedroRuns, check_pipeline_hooks_ran, is_range_run
from kedro_dagster.utils import (
    _create_pydantic_model_from_dict,
    _get_node_group_name,
    _get_op_outputs,
    _is_param_name,
    _normalize_group_override,
    format_dataset_name,
    format_node_name,
    get_asset_key_from_dataset_name,
    get_dataset_from_catalog,
    get_mlflow_run_metadata,
    is_nothing_asset_name,
    unformat_asset_name,
)

if TYPE_CHECKING:
    from kedro.io import CatalogProtocol
    from kedro.pipeline.node import Node
    from pluggy import PluginManager

    from kedro_dagster._partitions import AssetPlan, PartitionPlan


LOGGER = getLogger(__name__)


class NodeTranslator:
    """Translate Kedro nodes into Dagster ops and assets.

    The translator exposes two main translation methods:

    - `kedro_dagster.nodes.NodeTranslator.create_op` wraps a Kedro
      node function within a Dagster op for use inside graph-based jobs (used by
      `kedro_dagster.pipelines.PipelineTranslator`).
    - `kedro_dagster.nodes.NodeTranslator.create_asset` builds the
      graph-backed asset of a linked set of nodes, with one output per persisted
      dataset that the set writes.

    Partitions come from the load-time partition plan: it gives each asset its
    partition definition and each read of a partitioned dataset its mapping.

    Parameters
    ----------
    pipelines : list[Pipeline]
        Kedro pipelines used to derive assets and groups.
    catalog : CatalogProtocol
        Kedro catalog instance for dataset resolution.
    hook_manager : PluginManager
        Kedro hook manager to invoke node-related hooks.
    run_id : str
        Kedro run ID to forward to hooks. In Kedro < 1.0, this is
        called ``session_id``.
    named_resources : dict[str, ResourceDefinition]
        Pre-created Dagster resources keyed by name.
    env : str
        Kedro environment (used for namespacing asset keys/resources).
    mlflow_config : BaseModel or None, optional
        Optional MLflow configuration from the Kedro context.
    partition_plan : PartitionPlan or None
        Result of the load-time partition step: groups, asset plans and resolved mappings.
    kedro_runs : KedroRuns or None, optional
        Object in which `create_asset` records the `KedroAsset` of each asset. A new
        one is created when omitted.

    See Also
    --------
    `kedro_dagster.pipelines.PipelineTranslator` :
        Consumes ops produced by this translator.
    `kedro_dagster.catalog.CatalogTranslator` :
        Produces IO managers and partition info consumed here.
    `kedro_dagster.translator.KedroProjectTranslator` :
        Orchestrates the full translation pipeline.
    """

    def __init__(
        self,
        pipelines: list[Pipeline],
        catalog: "CatalogProtocol",
        hook_manager: "PluginManager",
        run_id: str,
        named_resources: dict[str, dg.ResourceDefinition],
        env: str,
        mlflow_config: BaseModel | None = None,
        partition_plan: "PartitionPlan | None" = None,
        kedro_runs: KedroRuns | None = None,
    ):
        self._pipelines = pipelines
        self._kedro_runs = kedro_runs if kedro_runs is not None else KedroRuns()
        self._catalog = catalog
        self._hook_manager = hook_manager
        self._run_id = run_id
        self._named_resources = named_resources
        self._env = env
        self._mlflow_config = mlflow_config
        self._partition_plan = partition_plan
        # Op definition of each node, by op name. `create_op` fills it.
        self._named_ops: dict[str, dg.OpDefinition] = {}

    def _get_node_parameters_config(self, node: "Node") -> dg.Config:
        """Generate a Dagster Config model mirroring Kedro node parameters.

        Kedro parameters are injected into the op/asset as a Pydantic-based
        Dagster ``Config`` model so that they can be overridden at job
        submission time while retaining validation.

        Parameters
        ----------
        node : Node
            Kedro node whose parameters will be loaded from the catalog.

        Returns
        -------
        Config
            Config subclass representing the node parameters (possibly empty).

        See Also
        --------
        `kedro_dagster.nodes.NodeTranslator.create_op` :
            Injects the resulting config into the Dagster op.
        """
        params: dict[str, Any] = {}
        for dataset_name in node.inputs:
            if _is_param_name(dataset_name):
                params[dataset_name] = self._catalog.load(dataset_name)

        # Node parameters are mapped to Dagster configs
        return _create_pydantic_model_from_dict(
            name="ParametersConfig",
            params=params,
            __base__=dg.Config,
            __config__=ConfigDict(extra="allow", frozen=False),
        )

    def _get_out_asset_params(
        self,
        dataset_name: str,
        asset_name: str,
        node: "Node",
        return_group_name: bool = False,
        return_kinds: bool = False,
    ) -> dict[str, Any]:
        """Compute ``AssetOut`` kwargs for an output dataset.

        This inspects the Kedro catalog entry to propagate metadata and to
        select a specific IO manager when the dataset is not in-memory.
        Optionally, it also annotates the asset with ``kinds`` for integration
        (e.g. MLflow).

        Parameters
        ----------
        dataset_name : str
            Kedro dataset name for the output.
        asset_name : str
            Dagster-safe asset name for the output.
        node : Node
            Kedro node being wrapped.
        return_group_name : bool, optional
            Whether to include ``group_name`` in the returned params.
        return_kinds : bool, optional
            Whether to include an explicit ``kinds`` set.

        Returns
        -------
        dict[str, Any]
            Keyword arguments to pass to ``AssetOut``.

        See Also
        --------
        `kedro_dagster.nodes.NodeTranslator.create_asset` :
            Calls this helper for each output dataset.
        `kedro_dagster.nodes.NodeTranslator.create_op` :
            Also calls this helper for op output definitions.
        """
        metadata = None
        # Without a description, Dagster would take the one of the op's return value.
        description = f"Kedro dataset `{dataset_name}`, written by node `{node.name}`."
        group_name = _get_node_group_name(node)
        # The values of in-memory datasets go through kedro_memory_io_manager when it is
        # registered, and never through the `io_manager` resource.
        io_manager_key = (
            KEDRO_MEMORY_IO_MANAGER_KEY if KEDRO_MEMORY_IO_MANAGER_KEY in self._named_resources else "io_manager"
        )

        if asset_name in self.asset_names:
            dataset = get_dataset_from_catalog(self._catalog, dataset_name)
            if dataset is not None:
                metadata = dict(getattr(dataset, "metadata", None) or {})
                description = metadata.pop("description", None) or description
                raw_group_name = metadata.pop("group_name", None)
                if raw_group_name is not None:
                    group_name = _normalize_group_override(raw_group_name)
                if not isinstance(dataset, MemoryDataset):
                    candidate_key = f"{self._env}__{asset_name}_io_manager"
                    if candidate_key in self._named_resources:
                        io_manager_key = candidate_key

        out_asset_params: dict[str, Any] = {
            "io_manager_key": io_manager_key,
            "metadata": metadata,
            "description": description,
        }

        if return_group_name:
            out_asset_params["group_name"] = group_name

        if return_kinds:
            kinds = {"kedro"}
            # Annotate MLflow kind only if MLflow resource is available
            if "mlflow" in self._named_resources:
                kinds.add("mlflow")
            out_asset_params["kinds"] = kinds

        return out_asset_params

    @property
    def asset_names(self) -> list[str]:
        """Return a list of all asset names referenced by the provided pipelines.

        Returns
        -------
        list[str]
            Unique asset names referenced across all pipelines.

        See Also
        --------
        `kedro_dagster.utils.format_dataset_name` :
            Formats each dataset name into a Dagster-safe asset name.
        `kedro_dagster.catalog.CatalogTranslator` :
            Provides the IO managers for the assets referenced here.
        """
        if not hasattr(self, "_asset_names"):
            asset_names: list[str] = []
            for dataset_name in sum(self._pipelines, Pipeline([])).datasets():
                asset_name = format_dataset_name(dataset_name)
                asset_names.append(asset_name)

            asset_names = list(set(asset_names))
            self._asset_names = asset_names

        return self._asset_names

    def create_op(self, node: "Node") -> dg.OpDefinition:
        """Create a Dagster op wrapping a Kedro node for use in a graph job.

        The op wires inputs/outputs to Dagster assets and propagates Kedro
        node hooks. A job run with a partition key runs the op once, for
        that key. The op definition of a node is created once: a later call
        returns the same definition, which `create_asset` uses too.

        The op fails when its run did not fire the Kedro pipeline hooks. See
        `kedro_dagster.execution.with_kedro_hooks`.

        Parameters
        ----------
        node : Node
            Kedro node to wrap.

        Returns
        -------
        OpDefinition
            Fully constructed Dagster op.

        See Also
        --------
        `kedro_dagster.nodes.NodeTranslator.create_asset` :
            Builds the graph-backed asset of a linked set of nodes from these ops.
        `kedro_dagster.pipelines.PipelineTranslator.translate_pipeline` :
            Consumes the ops produced here.
        """
        op_name = format_node_name(node.name)
        if op_name in self._named_ops:
            return self._named_ops[op_name]

        LOGGER.debug(f"Creating op for node '{node.name}'")
        plan = self._plan()

        ins: dict[str, dg.In] = {}
        for dataset_name in node.inputs:
            asset_name = format_dataset_name(dataset_name)
            if is_nothing_asset_name(self._catalog, dataset_name):
                ins[asset_name] = dg.In(dagster_type=dg.Nothing)
            elif not _is_param_name(dataset_name):
                asset_key = get_asset_key_from_dataset_name(dataset_name, self._env)
                ins[asset_name] = dg.In(asset_key=asset_key)

        out: dict[str, dg.Out] = {}
        for dataset_name in node.outputs:
            asset_name = format_dataset_name(dataset_name)
            if is_nothing_asset_name(self._catalog, dataset_name):
                out[asset_name] = dg.Out(dagster_type=dg.Nothing)
            else:
                out_asset_params = self._get_out_asset_params(
                    dataset_name=dataset_name, asset_name=asset_name, node=node
                )
                # An asset run does not select an output that no node of its graph reads.
                out[asset_name] = dg.Out(**out_asset_params, is_required=dataset_name not in self._unread_outputs)

        NodeParametersConfig = self._get_node_parameters_config(node)

        # Dagster 1.11 and later give each output of an asset graph the IO manager key
        # `io_manager`, and keep only the required resources when a run selects part of
        # the implicit asset job. Requiring `io_manager` here keeps it in such a run.
        required_resource_keys: list[str] = ["io_manager"]
        for dataset_name in node.inputs + node.outputs:
            asset_name = format_dataset_name(dataset_name)
            if f"{self._env}__{asset_name}_io_manager" in self._named_resources:
                required_resource_keys.append(f"{self._env}__{asset_name}_io_manager")

        # Require MLflow resource only if it's provided
        if "mlflow" in self._named_resources:
            required_resource_keys.append("mlflow")

        tags = {f"kedro_tag_{i + 1}": tag for i, tag in enumerate(node.tags)}

        @dg.op(
            name=op_name,
            description=f"Kedro node {node.name} wrapped as a Dagster op.",
            ins=ins,
            out=out,
            required_resource_keys=set(required_resource_keys),
            tags=tags,
        )
        def node_graph_op(context: dg.OpExecutionContext, config: NodeParametersConfig, **inputs):  # type: ignore[no-untyped-def, valid-type]
            """Execute the Kedro node as a Dagster op.

            Parameters
            ----------
            context : OpExecutionContext
                Dagster op execution context.
            config : Config
                Node parameters config model.
            **inputs
                Materialized inputs keyed by formatted asset names and
                parameters.

            Returns
            -------
            Any or tuple[Any, ...] or None
                Node outputs as a single value, tuple, or ``None`` when
                no outputs.
            """
            check_pipeline_hooks_ran(context)
            context.log.info(f"Running node `{node.name}` in graph. Dagster run_id = {context.run_id}")
            config_values = config.model_dump()  # type: ignore[attr-defined]

            # Merge params into inputs provided by Dagster
            inputs |= config_values
            inputs = {unformat_asset_name(in_asset_name): in_asset for in_asset_name, in_asset in inputs.items()}

            # In a run with a key, the partition parameters receive the run's key and window.
            values = partition_param_values(context, plan.partition_params, plan.grouping.groups.get(node.name))
            inputs = replace_partition_params(inputs, values)

            mlflow_metadata = None
            if hasattr(context.resources, "mlflow"):
                mlflow_metadata = get_mlflow_run_metadata(self._mlflow_config)

                if mlflow_metadata is not None:
                    context.log.info(
                        f"Active MLflow run detected. Experiment ID = {mlflow_metadata['mlflow_experiment_id']}, "
                        f"run ID = {mlflow_metadata['mlflow_run_id']}, run URL = {mlflow_metadata['mlflow_run_url']}, "
                        f"tracking URI = {mlflow_metadata['mlflow_tracking_uri']}"
                    )

                    context.instance.add_run_tags(
                        context.run_id,
                        mlflow_metadata,
                    )

                else:
                    context.log.info("No active MLflow run detected.")

            else:
                context.log.debug("MLflow resource not available in context.resources.")

            for in_dataset_name in node.inputs:
                if is_nothing_asset_name(self._catalog, in_dataset_name):
                    inputs[in_dataset_name] = None

            before_node_run_params = {
                "node": node,
                "catalog": self._catalog,
                "inputs": inputs,
                "is_async": False,
                "run_id": self._run_id,
            }

            self._hook_manager.hook.before_node_run(**before_node_run_params)

            try:
                outputs = node.run(inputs)

            except Exception as exc:
                self._hook_manager.hook.on_node_error(
                    error=exc,
                    node=node,
                    catalog=self._catalog,
                    inputs=inputs,
                    is_async=False,
                    run_id=self._run_id,
                )
                raise exc

            after_node_run_params = {
                "node": node,
                "catalog": self._catalog,
                "inputs": inputs,
                "outputs": outputs,
                "is_async": False,
                "run_id": self._run_id,
            }

            self._hook_manager.hook.after_node_run(**after_node_run_params)

            # Outputs with a Kedro IO manager record their materializations when they are saved.
            # A `DagsterNothingDataset` has no IO manager, so in a job run the op records its
            # event here. In an asset run, Dagster records the event of the asset output.
            asset_keys = context.assets_def.keys if context.has_assets_def else set()
            for out_dataset_name in node.outputs:
                if not is_nothing_asset_name(self._catalog, out_dataset_name):
                    continue

                asset_metadata = None
                if mlflow_metadata is not None:
                    asset_metadata = {
                        **mlflow_metadata,
                        "mlflow_run_url": dg.MetadataValue.url(mlflow_metadata["mlflow_run_url"]),
                    }

                asset_key = get_asset_key_from_dataset_name(out_dataset_name, self._env)
                if asset_key in asset_keys:
                    if asset_metadata is not None:
                        context.add_output_metadata(asset_metadata, output_name=format_dataset_name(out_dataset_name))
                else:
                    # One event per key the run covers: the run key, every key of a range, or no key.
                    partitions: list[str | None] = [None]
                    if context.has_partition_key:
                        partitions = [context.partition_key]
                    elif is_range_run(context.run_tags):
                        # A range run. `has_partition_key_range` raises on a built context of Dagster 1.10.
                        partitions = list(context.partition_keys)
                    for partition in partitions:
                        context.log_event(
                            dg.AssetMaterialization(asset_key=asset_key, partition=partition, metadata=asset_metadata)
                        )

                if outputs[out_dataset_name] == NOTHING_OUTPUT:
                    outputs[out_dataset_name] = None

            if context.has_assets_def and any(
                format_dataset_name(name) not in context.selected_output_names for name in outputs
            ):
                # An asset run selects only the outputs that the asset graph reads or writes.
                return (
                    dg.Output(value, output_name=format_dataset_name(name))
                    for name, value in outputs.items()
                    if format_dataset_name(name) in context.selected_output_names
                )
            if len(outputs) == 1:
                return next(iter(outputs.values()))
            if len(outputs) > 1:
                return tuple(outputs.values())

            return None

        self._named_ops[op_name] = node_graph_op
        return node_graph_op

    @cached_property
    def _nodes(self) -> dict[str, "Node"]:
        """Nodes of the translated pipelines, by name."""
        return {node.name: node for node in sum(self._pipelines, start=Pipeline([])).nodes}

    @cached_property
    def _unread_outputs(self) -> set[str]:
        """Outputs of asset graph nodes that no node of the same graph reads (see `_unread_outputs_of`)."""
        return {dataset for asset_plan in self._plan().assets for dataset in self._unread_outputs_of(asset_plan)}

    def _plan(self) -> "PartitionPlan":
        """Return the partition plan, computed over the translated pipelines when none was given."""
        if self._partition_plan is None:
            pipeline = sum(self._pipelines, start=Pipeline([]))
            self._partition_plan = plan_partitions(
                pipeline, self._catalog, jobs={}, translated=[node.name for node in pipeline.nodes]
            )
        return self._partition_plan

    def _written_by(self, dataset_name: str) -> str:
        """Return the ``written_by`` metadata of the asset of a dataset.

        One line per declared job that writes the dataset, ``no declared job``
        when a registered node writes it but no job selects that node, or
        ``outside this project`` when no registered node writes it.
        """
        plan = self._plan()
        writer = plan.writers.get(dataset_name)
        if writer is None:
            return "outside this project"
        jobs = [
            f"{self._env}__{job_name} (node: {writer})" for job_name, nodes in plan.job_nodes.items() if writer in nodes
        ]
        return "\n".join(jobs) or "no declared job"

    def _spec_partitions_def(self, dataset_name: str) -> dg.PartitionsDefinition | None:
        """Return the partition definition of the asset of a dataset that no translated node writes.

        The asset takes the group of the dataset's writer when a registered node writes
        it, and otherwise the partition definition of the dataset.
        """
        plan = self._plan()
        writer = plan.writers.get(dataset_name)
        if writer is not None:
            return plan.grouping.groups.get(writer)
        dataset = get_dataset_from_catalog(self._catalog, dataset_name)
        if isinstance(dataset, DagsterPartitionedDataset):
            return dataset._get_partitions_definition()
        return None

    def create_asset_spec(self, dataset_name: str) -> dg.AssetSpec:
        """Create the asset specification of a persisted dataset that no translated node writes.

        Parameters
        ----------
        dataset_name : str
            Kedro dataset name.

        Returns
        -------
        AssetSpec
            Specification with no parent, carrying the IO manager key of the dataset when
            it has a Kedro IO manager.
        """
        asset_name = format_dataset_name(dataset_name)
        dataset = get_dataset_from_catalog(self._catalog, dataset_name)
        metadata = dict(getattr(dataset, "metadata", None) or {})
        description = metadata.pop("description", "")
        raw_group_name = metadata.pop("group_name", None)
        if raw_group_name is not None:
            group_name = _normalize_group_override(raw_group_name)
        else:
            # A dataset read next to a `DagsterNothingDataset` is most likely part of the
            # pipeline of its reader, so it takes the reader's group.
            group_name = "external"
            for pipeline in self._pipelines:
                for pipeline_node in pipeline.nodes:
                    if dataset_name in pipeline_node.inputs and any(
                        is_nothing_asset_name(self._catalog, name) for name in pipeline_node.inputs
                    ):
                        group_name = _get_node_group_name(pipeline_node)
                        break

        spec = dg.AssetSpec(
            key=get_asset_key_from_dataset_name(dataset_name, env=self._env),
            group_name=group_name,
            partitions_def=self._spec_partitions_def(dataset_name),
            description=description,
            metadata={**metadata, "written_by": self._written_by(dataset_name)},
            kinds={"kedro"},
        )
        io_manager_key = f"{self._env}__{asset_name}_io_manager"
        if io_manager_key in self._named_resources:
            spec = spec.with_io_manager_key(io_manager_key=io_manager_key)
        return spec

    def _graph_nodes(self, asset_plan: "AssetPlan") -> list["Node"]:
        """Return the nodes of the graph of an asset, in topological order.

        Dagster requires every leaf op of the graph to write an asset. A node that
        writes no persisted dataset and feeds no node that does is left out of the
        graph.
        """
        plan = self._plan()
        nodes = Pipeline([self._nodes[name] for name in asset_plan.nodes]).nodes
        writers = {dataset: node for node in nodes for dataset in node.outputs}
        needed = {node.name for node in nodes if any(dataset in plan.persisted for dataset in node.outputs)}
        for node in reversed(nodes):
            if node.name in needed:
                needed |= {writers[dataset].name for dataset in node.inputs if dataset in writers}
        return [node for node in nodes if node.name in needed]

    def _unread_outputs_of(self, asset_plan: "AssetPlan") -> set[str]:
        """Return the datasets that a graph node writes and that the asset neither writes nor reads.

        They are the outputs read only by nodes left out of the graph. An asset run
        does not select them, so their op does not return them there.
        """
        plan = self._plan()
        nodes = self._graph_nodes(asset_plan)
        read = {dataset for node in nodes for dataset in node.inputs}
        return {
            dataset
            for node in nodes
            for dataset in node.outputs
            if dataset not in plan.persisted and dataset not in read
        }

    def create_asset(self, asset_plan: "AssetPlan") -> dg.AssetsDefinition:
        """Create the graph-backed asset of a linked set of nodes, or of linked sets merged.

        The graph holds the ops of the nodes that write a persisted dataset and of the
        nodes that feed them, the same op definitions as the job graphs. A node of the
        set that feeds no persisted dataset is left out of the graph and runs only in
        the jobs that select it. The asset has one output per persisted dataset that
        the set writes, and one input per persisted dataset that the graph reads and
        does not write. Datasets that are not persisted pass between the ops inside the graph. Each
        output has as parents the persisted datasets that its node reads, directly or
        through datasets inside the set that are not persisted. The asset cannot be
        subset, so Dagster runs every node of the graph together. When the asset is
        partitioned and every node of the graph opts in to range runs, a backfill of
        the asset runs up to the smallest maximum of these nodes in one run. Otherwise
        it runs one key per run. Nodes left out of the graph do not count.

        Parameters
        ----------
        asset_plan : AssetPlan
            Nodes, graph name and partition definition of the asset.

        Returns
        -------
        AssetsDefinition
            Graph-backed asset of the set.

        See Also
        --------
        `kedro_dagster.nodes.NodeTranslator.create_op` :
            Creates the op of each node of the graph.
        """
        LOGGER.debug(f"Creating asset '{asset_plan.graph_name}'")
        plan = self._plan()
        nodes = self._graph_nodes(asset_plan)
        writers = {dataset: node for node in nodes for dataset in node.outputs}
        graph_inputs = list(
            dict.fromkeys(
                dataset
                for node in nodes
                for dataset in node.inputs
                if dataset in plan.persisted and dataset not in writers
            )
        )
        graph_outputs = [dataset for node in nodes for dataset in node.outputs if dataset in plan.persisted]

        # Keys of the persisted datasets that each node reads, directly or through datasets of the set
        parents: dict[str, set[dg.AssetKey]] = {}
        for node in nodes:
            keys = parents[node.name] = set()
            for dataset in node.inputs:
                if dataset in plan.persisted:
                    keys.add(get_asset_key_from_dataset_name(dataset, self._env))
                elif dataset in writers:
                    keys |= parents[writers[dataset].name]

        def compose(**inputs: Any) -> dict[str, Any]:
            """Call the op of each node in order, and map the persisted outputs to the outputs of the graph."""
            handles = dict(inputs)
            for node in nodes:
                op = self.create_op(node)
                res = op(**{name: handles[name] for name in op.ins if name in handles})
                handles |= _get_op_outputs(res)
            return {format_dataset_name(dataset): handles[format_dataset_name(dataset)] for dataset in graph_outputs}

        graph_def = dg.graph(
            name=asset_plan.graph_name,
            description=f"Kedro nodes {', '.join(node.name for node in nodes)} wrapped as a Dagster graph.",
            ins={format_dataset_name(dataset): dg.GraphIn() for dataset in graph_inputs},
            out={format_dataset_name(dataset): dg.GraphOut() for dataset in graph_outputs},
        )(compose)

        partition_mappings: dict[str, dg.PartitionMapping] = {}
        if asset_plan.partitions_def is not None:
            for dataset in graph_inputs:
                upstream_plan = plan.dataset_assets.get(dataset)
                upstream_def = (
                    upstream_plan.partitions_def if upstream_plan is not None else self._spec_partitions_def(dataset)
                )
                if upstream_def is None:
                    continue
                mapping = next(
                    (plan.mappings[(node.name, dataset)] for node in nodes if (node.name, dataset) in plan.mappings),
                    None,
                )
                if mapping is not None:
                    partition_mappings[format_dataset_name(dataset)] = mapping

        descriptions, metadata, group_names, tags = {}, {}, {}, {}
        for dataset in graph_outputs:
            output_name = format_dataset_name(dataset)
            params = self._get_out_asset_params(
                dataset, output_name, node=writers[dataset], return_group_name=True, return_kinds=True
            )
            descriptions[output_name] = params["description"]
            metadata[output_name] = {**(params["metadata"] or {}), "written_by": self._written_by(dataset)}
            group_names[output_name] = params["group_name"]
            tags[output_name] = {f"dagster/kind/{kind}": "" for kind in sorted(params["kinds"])}

        maxima = [plan.range_maxima[node.name] for node in nodes if node.name in plan.range_maxima]
        backfill_policy = None
        if asset_plan.partitions_def is not None and len(maxima) == len(nodes):
            backfill_policy = dg.BackfillPolicy.multi_run(max_partitions_per_run=min(maxima))

        asset = dg.AssetsDefinition.from_graph(
            graph_def,
            keys_by_input_name={
                format_dataset_name(dataset): get_asset_key_from_dataset_name(dataset, self._env)
                for dataset in graph_inputs
            },
            keys_by_output_name={
                format_dataset_name(dataset): get_asset_key_from_dataset_name(dataset, self._env)
                for dataset in graph_outputs
            },
            internal_asset_deps={
                format_dataset_name(dataset): parents[writers[dataset].name] for dataset in graph_outputs
            },
            partitions_def=asset_plan.partitions_def,
            partition_mappings=partition_mappings or None,
            group_names_by_output_name=group_names,
            descriptions_by_output_name=descriptions,
            metadata_by_output_name=metadata,
            tags_by_output_name=tags,
            can_subset=False,
            backfill_policy=backfill_policy,
        )
        self._kedro_runs.assets[asset_plan.graph_name] = KedroAsset(
            nodes=tuple(nodes), keys=tuple(asset.keys), partitions_def=asset_plan.partitions_def
        )
        return asset

    def to_dagster(self) -> tuple[dict[str, dg.OpDefinition], dict[str, dg.AssetSpec | dg.AssetsDefinition]]:
        """Translate all Kedro nodes into Dagster ops and assets.

        Each node gets one op definition, which every job graph and every
        graph-backed asset uses, so that two graphs that hold the same node
        share one definition.

        Returns
        -------
        tuple[dict[str, OpDefinition], dict[str, AssetSpec | AssetsDefinition]]
            2-tuple of (ops, assets), where:

            - ops map op names, the node names in Dagster's naming, to the op
              definition of each node;
            - assets map the graph name of each linked set (for example
              ``clean_set``) to its graph-backed asset, and the Dagster name
              of each persisted dataset that no translated node writes to its
              ``AssetSpec``. The Dagster name is the dataset name with each
              character that is not a letter, a digit or an underscore, such
              as a dot, replaced by ``__``.

        See Also
        --------
        `kedro_dagster.nodes.NodeTranslator.create_op` :
            Creates individual op definitions.
        `kedro_dagster.nodes.NodeTranslator.create_asset` :
            Creates the graph-backed asset of a linked set.
        """
        LOGGER.info("Translating Kedro nodes to Dagster ops and assets...")
        plan = self._plan()
        default_pipeline: Pipeline = sum(self._pipelines, start=Pipeline([]))

        named_assets: dict[str, dg.AssetSpec | dg.AssetsDefinition] = {}
        for dataset_name in default_pipeline.inputs():
            if dataset_name in plan.persisted:
                LOGGER.debug(f"Creating asset spec for '{dataset_name}'...")
                named_assets[format_dataset_name(dataset_name)] = self.create_asset_spec(dataset_name)

        for pipeline_node in default_pipeline.nodes:
            LOGGER.debug(f"Processing node '{pipeline_node.name}'...")
            self.create_op(pipeline_node)

        for asset_plan in plan.assets:
            named_assets[asset_plan.graph_name] = self.create_asset(asset_plan)

        LOGGER.debug(f"Translated {len(self._named_ops)} op(s) and {len(named_assets)} asset(s)")
        return dict(self._named_ops), named_assets
