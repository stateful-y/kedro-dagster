"""Kedro pipeline hooks for Dagster op jobs.

Kedro fires ``before_pipeline_run``, ``after_pipeline_run`` and
``on_pipeline_error`` once per pipeline run. For the op jobs that
`kedro_dagster.pipelines.PipelineTranslator` builds, these hooks fire in
the Dagster run worker, the process that executes the execution plan:

- `kedro_dagster.execution.with_kedro_hooks` wraps a Dagster executor
  definition so that its executor fires the hooks around the execution of
  the plan.
- `kedro_dagster.execution.execute_in_process` fires the hooks around
  ``JobDefinition.execute_in_process``, which always replaces the job
  executor with Dagster's in-process executor.

Both take the Kedro data of the jobs, a mapping from Dagster job name to
`kedro_dagster.execution.KedroJob`. `PipelineTranslator` builds it, and
``KedroProjectTranslator.to_dagster`` returns it as
``DagsterCodeLocation.kedro_jobs``.

Both add the run tag ``kedro_dagster/pipeline_hooks``. The node ops of these
jobs check that tag and fail when it is missing, so that a run never executes
nodes without its pipeline hooks.

The hooks fire inside the run worker. When that process is killed, for
example by the operating system when it runs out of memory, no hook fires,
as with a killed ``kedro run`` process.
"""

import uuid
from collections.abc import Generator, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from logging import getLogger
from typing import TYPE_CHECKING, Any

import dagster as dg

if TYPE_CHECKING:
    from dagster._core.events import DagsterEvent
    from dagster._core.execution.context.system import PlanOrchestrationContext
    from dagster._core.execution.plan.plan import ExecutionPlan
    from dagster._core.execution.retries import RetryMode
    from dagster._core.execution.step_dependency_config import StepDependencyConfig
    from dagster._utils.error import SerializableErrorInfo
    from kedro.io import CatalogProtocol
    from kedro.pipeline import Pipeline
    from pluggy import PluginManager

LOGGER = getLogger(__name__)

PIPELINE_HOOKS_TAG = "kedro_dagster/pipeline_hooks"
"""Run tag set when kedro-dagster fired the pipeline hooks of the run."""

PIPELINE_HOOKS_NOT_RUN_MESSAGE = (
    "The Kedro pipeline hooks (`before_pipeline_run`, `after_pipeline_run` and `on_pipeline_error`) "
    "did not run for this Dagster run. kedro-dagster fires them from the executor of the run. "
    "To fix this, wrap the executor passed to `dg.Definitions` with "
    "`kedro_dagster.with_kedro_hooks(executor, dagster_code_location.kedro_jobs)` in `definitions.py`, "
    "and call `kedro_dagster.execute_in_process(job, dagster_code_location.kedro_jobs)` instead of "
    "`job.execute_in_process()`."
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
    """

    kedro_run: dg.ConfigurableResource
    pipeline: "Pipeline"
    hook_manager: "PluginManager"
    catalog: "CatalogProtocol"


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
    """Fire the pipeline hooks of one run of a kedro-dagster op job.

    Parameters
    ----------
    kedro_job : KedroJob
        Kedro data of the job.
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
    kedro_run_def : ConfigurableResource or None, optional
        ``kedro_run`` resource to use in place of the one of ``kedro_job``.
    """

    def __init__(
        self,
        kedro_job: KedroJob,
        run_config: Mapping[str, Any] | None,
        dagster_run_id: str,
        kedro_run_def: dg.ConfigurableResource | None = None,
    ) -> None:
        self._kedro_job = kedro_job
        self._dagster_run_id = dagster_run_id
        self._failure: BaseException | None = None
        kedro_run_config = (run_config or {}).get("resources", {}).get("kedro_run")
        resource_config = {"kedro_run": kedro_run_config} if kedro_run_config is not None else None
        with dg.build_resources(
            {"kedro_run": kedro_run_def if kedro_run_def is not None else kedro_job.kedro_run},
            resource_config=resource_config,
        ) as resources:
            self._kedro_run = resources.kedro_run

    @property
    def run_params(self) -> dict[str, Any]:
        """Run params of the ``kedro_run`` resource, with the Dagster run id."""
        return {**self._kedro_run.run_params, "dagster_run_id": self._dagster_run_id}

    def before_pipeline_run(self) -> None:
        """Fire ``after_context_created``, ``after_catalog_created`` and ``before_pipeline_run``."""
        self._kedro_run.after_context_created_hook()
        self._kedro_run.after_catalog_created_hook()
        self._kedro_job.hook_manager.hook.before_pipeline_run(
            run_params=self.run_params,
            pipeline=self._kedro_job.pipeline,
            catalog=self._kedro_job.catalog,
        )

    def after_pipeline_run(self) -> None:
        """Fire ``after_pipeline_run``."""
        # Kedro passes the pipeline's free outputs as `run_result`. A Dagster job does not
        # return them, so the hook receives an empty dictionary.
        self._kedro_job.hook_manager.hook.after_pipeline_run(
            run_params=self.run_params,
            run_result={},
            pipeline=self._kedro_job.pipeline,
            catalog=self._kedro_job.catalog,
        )

    def on_pipeline_error(self, error: BaseException) -> None:
        """Fire ``on_pipeline_error``.

        Parameters
        ----------
        error : BaseException
            Error that made the run fail.
        """
        self._kedro_job.hook_manager.hook.on_pipeline_error(
            error=error,
            run_params=self.run_params,
            pipeline=self._kedro_job.pipeline,
            catalog=self._kedro_job.catalog,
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


class _KedroPipelineHooksExecutor(dg.Executor):
    """Executor that fires the Kedro pipeline hooks around another executor.

    Parameters
    ----------
    inner : Executor
        Executor that executes the plan.
    kedro_jobs : Mapping[str, KedroJob]
        Kedro data of the jobs, by Dagster job name.
    """

    def __init__(self, inner: dg.Executor, kedro_jobs: Mapping[str, KedroJob]) -> None:
        self._inner = inner
        self._kedro_jobs = kedro_jobs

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

        Runs of jobs that are not in the mapping of Kedro jobs, such as asset
        jobs, are executed by the inner executor without hooks.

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
        kedro_job = self._kedro_jobs.get(dagster_run.job_name)
        if kedro_job is None:
            yield from self._inner.execute(plan_context, execution_plan)
            return

        hooks = _KedroPipelineHooks(kedro_job, dagster_run.run_config, dagster_run.run_id)
        with hooks.around_run():
            plan_context.instance.add_run_tags(dagster_run.run_id, {PIPELINE_HOOKS_TAG: "true"})
            for event in self._inner.execute(plan_context, execution_plan):
                if event.is_step_failure:
                    hooks.record_failure(_step_failure_to_exception(event))
                yield event


class _KedroPipelineHooksExecutorDefinition(dg.ExecutorDefinition):
    """Executor definition returned by `kedro_dagster.execution.with_kedro_hooks`."""


def with_kedro_hooks(executor_def: dg.ExecutorDefinition, kedro_jobs: Mapping[str, KedroJob]) -> dg.ExecutorDefinition:
    """Wrap a Dagster executor definition so that it fires the Kedro pipeline hooks.

    For each run of a job in ``kedro_jobs``, the wrapped executor fires
    ``before_pipeline_run`` before the plan executes, then
    ``after_pipeline_run`` when every step succeeded or ``on_pipeline_error``
    when a step failed. The hooks fire once per run, in the run worker
    process. Runs of other jobs, such as asset jobs, run without these hooks.

    Jobs with an executor in ``dagster.yml`` get a wrapped executor at
    translation time. Jobs without one use the executor passed to
    ``dg.Definitions``, which must be wrapped with this function.

    Parameters
    ----------
    executor_def : ExecutorDefinition
        Executor definition to wrap. Settings applied with ``.configured()``
        are kept.
    kedro_jobs : Mapping[str, KedroJob]
        Kedro data of the jobs, by Dagster job name, usually
        ``DagsterCodeLocation.kedro_jobs``. The executor reads it when a run
        starts, so jobs added to the mapping after wrapping are seen.

    Returns
    -------
    ExecutorDefinition
        Executor definition with the same name, config schema and
        requirements. Wrapping it again returns it unchanged, with its
        first mapping of Kedro jobs.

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
    >>> from kedro_dagster import with_kedro_hooks
    >>> executor = with_kedro_hooks(dg.multiprocess_executor.configured({"max_concurrent": 2}), {})
    >>> executor.name
    'multiprocess'
    >>> with_kedro_hooks(executor, {}) is executor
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
        return _KedroPipelineHooksExecutor(inner, kedro_jobs)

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
    kedro_jobs: Mapping[str, KedroJob],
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
    on failure. Jobs that are not in ``kedro_jobs`` are executed without
    hooks.

    Parameters
    ----------
    job : JobDefinition
        Job to execute.
    kedro_jobs : Mapping[str, KedroJob]
        Kedro data of the jobs, by Dagster job name, usually
        ``DagsterCodeLocation.kedro_jobs``.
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

    kedro_job = kedro_jobs.get(job.name)
    if kedro_job is None:
        return job.execute_in_process(run_id=run_id, tags=tags, **execute_kwargs)

    run_config_dict = run_config.to_config_dict() if isinstance(run_config, dg.RunConfig) else run_config
    run_id = run_id or str(uuid.uuid4())
    hooks = _KedroPipelineHooks(kedro_job, run_config_dict, run_id, kedro_run_def=(resources or {}).get("kedro_run"))
    with hooks.around_run():
        result = job.execute_in_process(
            run_id=run_id, tags={**(tags or {}), PIPELINE_HOOKS_TAG: "true"}, **execute_kwargs
        )
        if not result.success:
            step_failure = next((event for event in result.all_events if event.is_step_failure), None)
            if step_failure is not None:
                hooks.record_failure(_step_failure_to_exception(step_failure))
            else:
                hooks.record_failure(RuntimeError(f"The Dagster run {result.run_id} failed."))

    return result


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
