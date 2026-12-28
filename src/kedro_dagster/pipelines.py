"""Translation of Kedro pipelines to Dagster jobs.

This module contains `kedro_dagster.pipelines.PipelineTranslator`,
which takes Kedro pipelines and produces fully wired Dagster jobs, with one op
per Kedro node, Kedro pipeline hooks fired by the job executor, and resource
overrides per job."""

from logging import getLogger
from typing import TYPE_CHECKING, Any

import dagster as dg
from kedro.pipeline import Pipeline

from kedro_dagster.catalog import KEDRO_MEMORY_IO_MANAGER_KEY
from kedro_dagster.execution import KedroJob, KedroRuns, with_kedro_hooks
from kedro_dagster.kedro import KedroRunTranslator
from kedro_dagster.utils import (
    _get_op_outputs,
    _is_param_name,
    format_dataset_name,
    format_node_name,
    get_asset_key_from_dataset_name,
    get_filter_params_dict,
)

if TYPE_CHECKING:
    from kedro.framework.context import KedroContext
    from kedro.io import CatalogProtocol

    from kedro_dagster._partitions import PartitionPlan
    from kedro_dagster.config import KedroDagsterConfig

LOGGER = getLogger(__name__)


class PipelineTranslator:
    """Translator for Kedro pipelines to Dagster jobs.

    Parameters
    ----------
    dagster_config : KedroDagsterConfig
        Parsed configuration of the Dagster repository.
    context : KedroContext
        Active Kedro context (provides catalog and hooks).
    catalog : CatalogProtocol
        Kedro data catalog.
    project_path : str
        Path to the Kedro project.
    env : str
        Kedro environment used for namespacing.
    run_id : str
        Kedro run ID. In Kedro < 1.0, this is called ``session_id``.
    named_assets : dict[str, AssetSpec | AssetsDefinition]
        Assets of the code location. A job reads the ``AssetSpec`` of each
        input that no translated node writes from it.
    named_ops : dict[str, OpDefinition]
        Op definition of each node, by op name. Every job uses these
        definitions, so that two jobs that hold a node share its op.
    named_resources : dict[str, ResourceDefinition]
        Mapping of resource name to resource definition.
    named_executors : dict[str, ExecutorDefinition]
        Mapping of executor name to executor definition.
    named_loggers : dict[str, LoggerDefinition]
        Mapping of logger name to logger definition.
    enable_mlflow : bool
        Whether MLflow integration is enabled.
    partition_plan : PartitionPlan or None
        Result of the load-time partition step: groups, asset plans and resolved mappings.
    kedro_runs : KedroRuns or None
        Object that the executors of the jobs read. The translator adds the
        Kedro data of each job it builds to its ``jobs``. A new object is
        created when omitted.

    Attributes
    ----------
    kedro_runs : KedroRuns
        The object given as ``kedro_runs``, or the one created.

    See Also
    --------
    `kedro_dagster.translator.KedroProjectTranslator` :
        Orchestrates the full project translation.
    `kedro_dagster.nodes.NodeTranslator` :
        Translates individual Kedro nodes.
    """

    def __init__(
        self,
        dagster_config: "KedroDagsterConfig",
        context: "KedroContext",
        catalog: "CatalogProtocol",
        project_path: str,
        env: str,
        run_id: str,
        named_assets: dict[str, dg.AssetSpec | dg.AssetsDefinition],
        named_ops: dict[str, dg.OpDefinition],
        named_resources: dict[str, dg.ResourceDefinition],
        named_executors: dict[str, dg.ExecutorDefinition],
        named_loggers: dict[str, dg.LoggerDefinition],
        enable_mlflow: bool,
        partition_plan: "PartitionPlan | None" = None,
        kedro_runs: KedroRuns | None = None,
    ):
        self._dagster_config = dagster_config
        self._context = context
        self._catalog = catalog
        self._project_path = project_path
        self._env = env
        self._run_id = run_id
        self._hook_manager = context._hook_manager
        self._named_assets = named_assets
        self._named_ops = named_ops
        self._named_resources = named_resources
        self._named_executors = named_executors
        self._named_loggers = named_loggers
        self._enable_mlflow = enable_mlflow
        self._partition_plan = partition_plan
        self._warned_nodes: set[str] = set()
        self.kedro_runs = kedro_runs if kedro_runs is not None else KedroRuns()

    def translate_pipeline(
        self,
        pipeline: Pipeline,
        pipeline_name: str,
        filter_params: dict[str, Any],
        job_name: str,
        executor_def: dg.ExecutorDefinition | None = None,
        logger_defs: dict[str, dg.LoggerDefinition] | None = None,
        loggers_config: dict[str, Any] | None = None,
    ) -> dg.JobDefinition:
        """Translate a Kedro pipeline into a Dagster job with one op per node.

        The job takes the partition definition of its nodes' group from the
        load-time partition step, so a run of a keyed job covers one key.

        Parameters
        ----------
        pipeline : Pipeline
            Kedro pipeline.
        pipeline_name : str
            Name of the Kedro pipeline.
        filter_params : dict[str, Any]
            Filter parameters for the pipeline.
        job_name : str
            Name of the job.
        executor_def : ExecutorDefinition or None, optional
            Executor definition. It is wrapped with
            `kedro_dagster.execution.with_kedro_hooks` and ``kedro_runs`` so
            that the job fires the Kedro pipeline hooks. ``None`` lets the
            job use the executor of ``dg.Definitions``.
        logger_defs : dict[str, LoggerDefinition] or None, optional
            Logger definitions.
        loggers_config : dict[str, Any] or None, optional
            Logger configurations.

        Returns
        -------
        JobDefinition
            Dagster job definition.

        See Also
        --------
        `kedro_dagster.pipelines.PipelineTranslator.to_dagster` :
            Iterates over configured jobs and calls this method.
        """

        @dg.graph(
            name=f"{self._env}__{job_name}",
            description=f"Job derived from pipeline associated to `{job_name}` in env `{self._env}`.",
            out=None,
        )
        def pipeline_graph() -> None:
            """Compose the Dagster graph for a single Kedro pipeline."""
            # Collect input assets
            materialized_in_assets: dict[str, Any] = {}
            for dataset_name in pipeline.inputs():
                asset_name = format_dataset_name(dataset_name)
                if not _is_param_name(dataset_name):
                    # The specification of a dataset that no translated node writes, or else the
                    # key and the IO manager of the dataset.
                    spec = self._named_assets.get(asset_name)
                    if isinstance(spec, dg.AssetSpec):
                        materialized_in_assets[asset_name] = spec
                    else:
                        asset_key = get_asset_key_from_dataset_name(dataset_name, self._env)
                        io_manager_key = f"{self._env}__{asset_name}_io_manager"
                        if io_manager_key not in self._named_resources:
                            # An in-memory input has no Kedro IO manager. Its value goes through
                            # kedro_memory_io_manager when it is registered, as in the node ops.
                            io_manager_key = (
                                KEDRO_MEMORY_IO_MANAGER_KEY
                                if KEDRO_MEMORY_IO_MANAGER_KEY in self._named_resources
                                else "io_manager"
                            )
                        materialized_in_assets[asset_name] = dg.AssetSpec(key=asset_key).with_io_manager_key(
                            io_manager_key
                        )

            # Iterate in topological order over layers of the pipeline
            for layer in pipeline.grouped_nodes:
                for node in layer:
                    op_name = format_node_name(node.name)

                    inputs_kwargs: dict[str, Any] = {}
                    for in_dataset_name in node.inputs:
                        in_asset_name = format_dataset_name(in_dataset_name)
                        if _is_param_name(in_dataset_name):
                            continue

                        if in_asset_name in materialized_in_assets:
                            inputs_kwargs[in_asset_name] = materialized_in_assets[in_asset_name]

                    res = self._named_ops[op_name](**inputs_kwargs)

                    materialized_out_assets_op = _get_op_outputs(res)

                    for out_dataset in node.outputs:
                        out_asset_name = format_dataset_name(out_dataset)
                        out_asset = materialized_out_assets_op.get(out_asset_name)

                        if out_asset is not None:
                            materialized_in_assets[out_asset_name] = out_asset

        kedro_run_translator = KedroRunTranslator(
            context=self._context,
            catalog=self._catalog,
            project_path=self._project_path,
            env=self._env,
            run_id=self._run_id,
        )

        kedro_run_resource = kedro_run_translator.to_dagster(
            pipeline_name=pipeline_name,
            filter_params=filter_params,
        )
        resource_defs = {"kedro_run": kedro_run_resource}

        for dataset_name in pipeline.all_inputs() | pipeline.all_outputs():
            asset_name = format_dataset_name(dataset_name)
            if f"{self._env}__{asset_name}_io_manager" in self._named_resources:
                resource_defs[f"{self._env}__{asset_name}_io_manager"] = self._named_resources[
                    f"{self._env}__{asset_name}_io_manager"
                ]

        # The values of in-memory datasets pass between the ops through this IO manager.
        if KEDRO_MEMORY_IO_MANAGER_KEY in self._named_resources:
            resource_defs[KEDRO_MEMORY_IO_MANAGER_KEY] = self._named_resources[KEDRO_MEMORY_IO_MANAGER_KEY]

        # Expose mlflow resource only if provided
        if "mlflow" in self._named_resources:
            resource_defs |= {"mlflow": self._named_resources["mlflow"]}

        # A job without an executor uses the executor passed to `dg.Definitions`,
        # which `definitions.py` wraps with `with_kedro_hooks`.
        if executor_def is not None:
            executor_def = with_kedro_hooks(executor_def, self.kedro_runs)

        partitions_def = None
        if self._partition_plan is not None:
            partitions_def = self._partition_plan.job_partitions.get(job_name)
            for node in pipeline.nodes:
                warning = self._partition_plan.grouping.warnings.get(node.name)
                if warning is not None and node.name not in self._warned_nodes:
                    self._warned_nodes.add(node.name)
                    LOGGER.warning(warning)

        job = pipeline_graph.to_job(
            name=f"{self._env}__{job_name}",
            resource_defs=resource_defs,
            executor_def=executor_def,
            partitions_def=partitions_def,
            logger_defs=logger_defs,
            config=loggers_config,
        )

        self.kedro_runs.jobs[job.name] = KedroJob(
            kedro_run=kedro_run_resource,
            pipeline=pipeline,
            hook_manager=self._hook_manager,
            catalog=self._catalog,
            partitions_def=partitions_def,
        )

        return job

    def to_dagster(self) -> dict[str, dg.JobDefinition]:
        """Translate the Kedro pipelines into Dagster jobs.

        Returns
        -------
        dict[str, JobDefinition]
            Translated Dagster jobs keyed by job name.

        See Also
        --------
        `kedro_dagster.pipelines.PipelineTranslator.translate_pipeline` :
            Translates a single Kedro pipeline.
        """
        LOGGER.info("Translating Kedro pipelines to Dagster jobs...")
        # Lazy import to avoid circular dependency
        from kedro.framework.project import pipelines

        named_jobs: dict[str, dg.JobDefinition] = {}
        if self._dagster_config.jobs is None:
            LOGGER.debug("No jobs defined in configuration")
            return named_jobs

        LOGGER.debug(f"Processing {len(self._dagster_config.jobs)} job(s)")
        for job_name, job_config in self._dagster_config.jobs.items():
            LOGGER.debug(f"Translating job '{job_name}'...")
            pipeline_config = job_config.pipeline

            pipeline_name = pipeline_config.pipeline_name
            filter_params = get_filter_params_dict(pipeline_config.model_dump())
            pipeline = pipelines.get(pipeline_name).filter(**filter_params)

            # Handle executor configuration (string reference or inline config)
            executor_def = None
            executor_config = job_config.executor
            if executor_config is not None:
                if isinstance(executor_config, str):
                    # String reference to named executor
                    if executor_config in self._named_executors:
                        executor_def = self._named_executors[executor_config]
                    else:
                        msg = f"Executor '{executor_config}' not found. Available executors: {list(self._named_executors.keys())}"
                        LOGGER.error(msg)
                        raise ValueError(msg)
                else:
                    # Inline executor configuration - look for job-specific executor
                    job_executor_name = f"{job_name}__executor"
                    if job_executor_name in self._named_executors:
                        executor_def = self._named_executors[job_executor_name]
                    else:
                        msg = f"Job-specific executor '{job_executor_name}' not found. Available executors: {list(self._named_executors.keys())}"
                        LOGGER.error(msg)
                        raise ValueError(msg)

            # Handle logger configurations (string references and/or inline configs)
            logger_defs, logger_configs = {}, {}
            if job_config.loggers:
                LOGGER.debug(f"Processing {len(job_config.loggers)} loggers for job '{job_name}'...")
                for idx, logger_config in enumerate(job_config.loggers):
                    if isinstance(logger_config, str):
                        # String reference to named logger
                        if logger_config in self._named_loggers:
                            logger_defs[logger_config] = self._named_loggers[logger_config]
                        else:
                            msg = f"Logger '{logger_config}' not found. Available loggers: {list(self._named_loggers.keys())}"
                            LOGGER.error(msg)
                            raise ValueError(msg)

                        # If logger_config exists in _named_loggers, then loggers must exist - we assert for mypy
                        assert self._dagster_config.loggers is not None  # noqa: S101
                        logger_configs[logger_config] = self._dagster_config.loggers[logger_config]

                    else:
                        # Inline logger configuration - look for job-specific logger
                        job_logger_name = f"{job_name}__logger_{idx}"
                        if job_logger_name in self._named_loggers:
                            logger_defs[job_logger_name] = self._named_loggers[job_logger_name]
                        else:
                            msg = f"Job-specific logger '{job_logger_name}' for inline logger configuration not found."
                            LOGGER.error(msg)
                            raise ValueError(msg)

                        logger_configs[job_logger_name] = logger_config

            loggers_config = {}
            if logger_configs:
                loggers_config = {
                    "loggers": {
                        name: {"config": logger_config.model_dump()} for name, logger_config in logger_configs.items()
                    }
                }

            job = self.translate_pipeline(
                pipeline=pipeline,
                pipeline_name=pipeline_name,
                filter_params=filter_params,
                job_name=job_name,
                executor_def=executor_def,
                logger_defs=logger_defs,
                loggers_config=loggers_config,
            )

            named_jobs[job_name] = job
            LOGGER.debug(f"Successfully translated job '{job_name}'")

        LOGGER.debug(f"Translated {len(named_jobs)} Dagster job(s)")
        return named_jobs
