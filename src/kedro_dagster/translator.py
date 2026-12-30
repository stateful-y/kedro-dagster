"""High-level translation from a Kedro project into a Dagster code location.

This module orchestrates the end-to-end conversion from a Kedro project
into a Dagster code location composed of assets, jobs, resources, schedules
and loggers. It bootstraps the Kedro session, loads configuration,
translates the catalog and nodes, and wires the resulting definitions together."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from logging import getLogger
from pathlib import Path
from typing import TYPE_CHECKING

import dagster as dg

from kedro_dagster._partitions import PartitionPlan, plan_partitions
from kedro_dagster.catalog import KEDRO_MEMORY_IO_MANAGER_KEY, CatalogTranslator, kedro_memory_io_manager
from kedro_dagster.config import MemoryStorageOptions, PartitionParamsOptions, RangeRunsOptions, get_dagster_config
from kedro_dagster.dagster import (
    ExecutorCreator,
    LoggerCreator,
    ScheduleCreator,
)
from kedro_dagster.execution import KedroRuns
from kedro_dagster.factory import expand_job_factories
from kedro_dagster.kedro import KedroRunTranslator
from kedro_dagster.nodes import NodeTranslator
from kedro_dagster.pipelines import PipelineTranslator
from kedro_dagster.utils import (
    find_kedro_project,
    get_filter_params_dict,
    get_mlflow_resource_from_config,
    is_mlflow_enabled,
)

if TYPE_CHECKING:
    from kedro.pipeline import Pipeline
    from pydantic import BaseModel

LOGGER = getLogger(__name__)


@dataclass
class DagsterCodeLocation:
    """A typed container for all artifacts that make up a Dagster code location.

    Attributes
    ----------
    named_assets : dict[str, AssetSpec | AssetsDefinition]
        Graph-backed asset of each linked set of nodes, keyed by its graph
        name (for example ``clean_set``), and the ``AssetSpec`` of each
        persisted dataset that no translated node writes, keyed by the
        Dagster name of the dataset: the dataset name with each character
        that is not a letter, a digit or an underscore, such as a dot,
        replaced by ``__``.
    named_resources : dict[str, ResourceDefinition]
        Dictionary of named Dagster resources.
    named_jobs : dict[str, JobDefinition]
        Dictionary of named Dagster jobs.
    named_executors : dict[str, ExecutorDefinition]
        Dictionary of named Dagster executors.
    named_schedules : dict[str, ScheduleDefinition]
        Dictionary of named Dagster schedules.
    named_sensors : dict[str, SensorDefinition]
        Always empty. kedro-dagster creates no sensor. The field is kept so
        that ``definitions.py`` files that pass it to ``dg.Definitions``
        keep working.
    named_loggers : dict[str, LoggerDefinition]
        Dictionary of named Dagster loggers.
    kedro_runs : KedroRuns
        Kedro data of the jobs and assets of the code location. Pass it to
        `kedro_dagster.execution.with_kedro_hooks`,
        `kedro_dagster.execution.execute_in_process` and
        `kedro_dagster.execution.materialize`.

    See Also
    --------
    `kedro_dagster.translator.KedroProjectTranslator.to_dagster` :
        Produces instances of this dataclass.
    """

    named_assets: dict[str, dg.AssetSpec | dg.AssetsDefinition]
    named_resources: dict[str, dg.ResourceDefinition]
    named_jobs: dict[str, dg.JobDefinition]
    named_executors: dict[str, dg.ExecutorDefinition]
    named_schedules: dict[str, dg.ScheduleDefinition]
    named_sensors: dict[str, dg.SensorDefinition]
    named_loggers: dict[str, dg.LoggerDefinition]
    kedro_runs: KedroRuns = field(default_factory=KedroRuns)


class KedroProjectTranslator:
    """Translate a Kedro project into a Dagster code location.

    Parameters
    ----------
    env : str
        Kedro environment to use.
    project_path : Path or None, optional
        Path to the Kedro project. If omitted, auto-discovered.
    conf_source : str or None, optional
        Optional path to the Kedro configuration source directory.

    See Also
    --------
    `kedro_dagster.translator.DagsterCodeLocation` :
        Container returned by `to_dagster`.
    """

    def __init__(
        self,
        env: str,
        project_path: Path | None = None,
        conf_source: str | None = None,
    ) -> None:
        self._project_path: Path
        if project_path is None:
            self._project_path = find_kedro_project(Path.cwd()) or Path.cwd()
        else:
            self._project_path = project_path

        self._env: str = env

        self.initialize_kedro(conf_source=conf_source)

    def initialize_kedro(self, conf_source: str | None = None) -> None:
        """Initialize Kedro context and pipelines for translation.

        This bootstraps the Kedro project, starts a session, loads the context,
        and discovers pipelines to prepare for translation.

        Parameters
        ----------
        conf_source : str or None, optional
            Optional configuration source directory.

        See Also
        --------
        `kedro_dagster.translator.KedroProjectTranslator.to_dagster` :
            Orchestrates translation after initialization.
        `kedro_dagster.translator.KedroProjectTranslator.get_defined_pipelines` :
            Uses pipelines discovered during initialization.
        """
        # Lazy import to avoid circular dependency
        from kedro.framework.project import find_pipelines
        from kedro.framework.session import KedroSession
        from kedro.framework.startup import bootstrap_project

        LOGGER.info("Initializing Kedro project...")

        LOGGER.debug(f"Bootstrapping Kedro project at path: {self._project_path}")
        self._project_metadata = bootstrap_project(self._project_path)
        LOGGER.debug(f"Project name: {self._project_metadata.project_name}")

        LOGGER.debug(
            f"Creating Kedro session with project path: {self._project_path}, environment: {self._env}, conf_source: {conf_source}"
        )
        self._session = KedroSession.create(
            project_path=self._project_path,
            env=self._env,
            conf_source=conf_source,
        )

        self._session_id = self._session.session_id
        LOGGER.debug(f"Session created with ID: {self._session_id}")

        LOGGER.info("Loading Kedro context...")
        self._context = self._session.load_context()

        LOGGER.info("Getting Kedro catalog...")
        self._catalog = self._context.catalog

        self._pipelines = find_pipelines()

        LOGGER.info("Kedro initialization complete.")

    def get_defined_pipelines(self, dagster_config: "BaseModel", translate_all: bool) -> list["Pipeline"]:
        """Resolve the list of pipelines to translate.

        Parameters
        ----------
        dagster_config : BaseModel
            Validated configuration for Kedro-Dagster.
        translate_all : bool
            If ``True``, translate all registered pipelines; otherwise, only
            those referenced by jobs in the configuration.

        Returns
        -------
        list[Pipeline]
            Kedro pipelines to translate.

        See Also
        --------
        `kedro_dagster.utils.get_filter_params_dict` :
            Extracts filter parameters from pipeline config.
        `kedro_dagster.translator.KedroProjectTranslator.to_dagster` :
            Calls this to determine which pipelines to translate.
        """
        # Lazy import to avoid circular dependency
        from kedro.framework.project import pipelines

        if translate_all:
            return list(pipelines.values())

        return list(self._get_job_pipelines(dagster_config).values())

    @staticmethod
    def _get_job_pipelines(dagster_config: "BaseModel") -> dict[str, "Pipeline"]:
        """Return the filtered Kedro pipeline of each declared job, by job name."""
        from kedro.framework.project import pipelines

        job_pipelines = {}
        for job_name, job_config in (dagster_config.jobs or {}).items():
            pipeline_config = job_config.pipeline.model_dump()
            pipeline_name = pipeline_config.get("pipeline_name", "__default__")
            filter_params = get_filter_params_dict(pipeline_config)
            job_pipelines[job_name] = pipelines.get(pipeline_name).filter(**filter_params)
        return job_pipelines

    def create_partition_plan(self, dagster_config: "BaseModel", defined_pipelines: list["Pipeline"]) -> PartitionPlan:
        """Run the load-time partition step over every registered pipeline.

        The step starts from the translated pipelines and adds each other registered
        pipeline in registry order. A pipeline that Kedro cannot add, because two nodes
        would write the same dataset or share a name, is left out with a warning. Each
        warning of the step is logged once, whether or not a declared job selects its node.

        Parameters
        ----------
        dagster_config : BaseModel
            Validated configuration for Kedro-Dagster, with job factories expanded.
        defined_pipelines : list[Pipeline]
            Kedro pipelines to translate.

        Returns
        -------
        PartitionPlan
            Groups, job definitions, asset plans and resolved mappings.

        See Also
        --------
        `kedro_dagster.translator.KedroProjectTranslator.to_dagster` :
            Calls this before building the translators.
        """
        from kedro.framework.project import pipelines
        from kedro.pipeline import Pipeline
        from kedro.pipeline.pipeline import CircularDependencyError, OutputNotUniqueError

        registered = sum(defined_pipelines, start=Pipeline([]))
        for name, pipeline in pipelines.items():
            try:
                registered += pipeline
            except (OutputNotUniqueError, CircularDependencyError, ValueError) as error:
                LOGGER.warning(
                    "Registered pipeline '%s' is left out of the partition grouping, "
                    "because Kedro cannot add it to the other pipelines: %s",
                    name,
                    error,
                )
        translated = {node.name for pipeline in defined_pipelines for node in pipeline.nodes}
        partition_params = dagster_config.partition_params or PartitionParamsOptions()
        range_runs = dagster_config.range_runs or RangeRunsOptions()
        plan = plan_partitions(
            pipeline=registered,
            catalog=self._catalog,
            jobs=self._get_job_pipelines(dagster_config),
            translated=translated,
            partition_params=partition_params.names,
            max_keys_per_run=range_runs.max_keys_per_run,
            range_nodes={name: options.max_keys_per_run for name, options in range_runs.nodes.items()},
        )
        for warning in plan.grouping.warnings.values():
            LOGGER.warning(warning)
        return plan

    def create_memory_io_manager(self, dagster_config: "BaseModel") -> dg.IOManagerDefinition:
        """Build the IO manager of in-memory values from the ``memory_storage`` block.

        Parameters
        ----------
        dagster_config : BaseModel
            Validated configuration for Kedro-Dagster.

        Returns
        -------
        IOManagerDefinition
            Definition of `kedro_dagster.catalog.KedroMemoryIOManager`, opened
            with the ``credentials.yml`` entry that ``memory_storage.credentials``
            names, if any.

        Raises
        ------
        ValueError
            If ``memory_storage.credentials`` names no entry of ``credentials.yml``,
            or an entry that is not a mapping.
        """
        options = dagster_config.memory_storage or MemoryStorageOptions()
        storage_options = None
        if options.credentials is not None:
            credentials = self._context._get_config_credentials()
            if options.credentials not in credentials:
                raise ValueError(
                    f"`memory_storage.credentials` in dagster.yml names '{options.credentials}', which is not an "
                    f"entry of credentials.yml. Add the entry '{options.credentials}' to credentials.yml, or remove "
                    "`memory_storage.credentials`."
                )
            entry = credentials[options.credentials]
            if not isinstance(entry, Mapping):
                raise ValueError(
                    f"The entry '{options.credentials}' of credentials.yml, which `memory_storage.credentials` names, "
                    "is not a mapping. Give it the fsspec storage options of the base path, such as `key`, `secret` "
                    "and `client_kwargs`."
                )
            storage_options = dict(entry)
        return kedro_memory_io_manager(options.base_path, storage_options)

    def to_dagster(self, translate_all: bool = False) -> DagsterCodeLocation:
        """Translate the Kedro project into a Dagster code location.

        Parameters
        ----------
        translate_all : bool, optional
            Whether to translate every registered pipeline or only those
            referenced in the ``dagster.yml`` configuration. With ``True``,
            the persisted datasets written by the nodes that no job selects
            are assets that can be launched from the asset page, and their
            ``written_by`` metadata reads ``no declared job``. A raw input of
            such a pipeline is an ``AssetSpec``, which cannot be launched, and
            an in-memory dataset is not an asset.

        Returns
        -------
        DagsterCodeLocation
            Translated Dagster code location composed of assets, jobs,
            resources, and more.

        Raises
        ------
        DatasetError
            If Kedro cannot build the dataset of a catalog entry that a
            translated node uses.
        ValueError
            If ``dagster.yml`` does not match the configuration model, if the
            job factories cannot be expanded, if the nodes, jobs and
            datasets do not pass the checks of the load-time partition step, if
            ``memory_storage.credentials`` names no usable entry of
            ``credentials.yml``, if a job names an executor or a logger that is
            not declared, or if the fields of a schedule do not fit its job.

        See Also
        --------
        `kedro_dagster.translator.DagsterCodeLocation` :
            Container returned by this method.
        """
        LOGGER.info("Translating Kedro project into Dagster...")

        dagster_config = get_dagster_config(self._context)
        # Expand any job-factory keys ('{placeholder}' markers) into concrete jobs
        # once, before any consumer reads dagster_config.jobs. Downstream creators
        # (pipeline/executor/schedule/sensor) then see only concrete jobs.
        from kedro.framework.project import pipelines

        dagster_config = expand_job_factories(dagster_config, pipelines)

        kedro_run_translator = KedroRunTranslator(
            context=self._context,
            catalog=self._catalog,
            project_path=str(self._project_path),
            env=self._env,
            run_id=self._session_id,
        )
        kedro_run_resource = kedro_run_translator.to_dagster(
            pipeline_name="__default__",
            filter_params={},
        )
        named_resources: dict[str, dg.ResourceDefinition] = {"kedro_run": kedro_run_resource}

        mlflow_config = None
        if is_mlflow_enabled():
            # Add MLflow resource only if MLflow is installed and configured on the context
            mlflow_config = getattr(self._context, "mlflow", None)
            if mlflow_config is not None:
                named_resources["mlflow"] = get_mlflow_resource_from_config(mlflow_config)
            else:
                LOGGER.info("MLflow is installed but not configured on the Kedro context; skipping MLflow resource.")

        self.logger_creator = LoggerCreator(dagster_config=dagster_config)
        named_loggers = self.logger_creator.create_loggers()

        defined_pipelines = self.get_defined_pipelines(dagster_config=dagster_config, translate_all=translate_all)
        partition_plan = self.create_partition_plan(dagster_config, defined_pipelines)
        kedro_runs = KedroRuns(
            kedro_run=kedro_run_resource,
            hook_manager=self._context._hook_manager,
            catalog=self._catalog,
            pipelines={name: frozenset(node.name for node in pipeline.nodes) for name, pipeline in pipelines.items()},
            tracking_sets=partition_plan.tracking_sets,
            range_maxima=partition_plan.range_maxima,
        )
        self.catalog_translator = CatalogTranslator(
            catalog=self._catalog,
            pipelines=defined_pipelines,
            hook_manager=self._context._hook_manager,
            env=self._env,
            partition_plan=partition_plan,
            mlflow_config=mlflow_config,
        )
        named_io_managers = self.catalog_translator.to_dagster()
        named_resources |= named_io_managers
        named_resources[KEDRO_MEMORY_IO_MANAGER_KEY] = self.create_memory_io_manager(dagster_config)

        self.node_translator = NodeTranslator(
            pipelines=defined_pipelines,
            catalog=self._catalog,
            hook_manager=self._context._hook_manager,
            run_id=self._session_id,
            named_resources=named_resources,
            env=self._env,
            mlflow_config=mlflow_config,
            partition_plan=partition_plan,
            kedro_runs=kedro_runs,
        )
        named_ops, named_assets = self.node_translator.to_dagster()

        self.executor_creator = ExecutorCreator(dagster_config=dagster_config)
        named_executors = self.executor_creator.create_executors()

        self.pipeline_translator = PipelineTranslator(
            dagster_config=dagster_config,
            context=self._context,
            catalog=self._catalog,
            project_path=str(self._project_path),
            env=self._env,
            run_id=self._session_id,
            named_assets=named_assets,
            named_ops=named_ops,
            named_resources=named_resources,
            named_executors=named_executors,
            named_loggers=named_loggers,
            enable_mlflow=is_mlflow_enabled() and hasattr(self._context, "mlflow"),
            partition_plan=partition_plan,
            kedro_runs=kedro_runs,
        )
        named_jobs = self.pipeline_translator.to_dagster()

        self.schedule_creator = ScheduleCreator(dagster_config=dagster_config, named_jobs=named_jobs)
        named_schedules = self.schedule_creator.create_schedules()

        LOGGER.info("Kedro project successfully translated into Dagster.")

        return DagsterCodeLocation(
            named_resources=named_resources,
            named_assets=named_assets,
            named_jobs=named_jobs,
            named_executors=named_executors,
            named_schedules=named_schedules,
            named_sensors={},
            named_loggers=named_loggers,
            kedro_runs=kedro_runs,
        )
