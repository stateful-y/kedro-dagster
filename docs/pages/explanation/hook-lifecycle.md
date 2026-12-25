# Hook Lifecycle

How Kedro hooks are preserved across the Dagster execution boundary.

## Overview

Kedro's hook system provides extension points at key moments in a pipeline
run: before and after context creation, catalog creation, pipeline execution,
and individual node execution. Kedro-Dagster preserves this hook system by
firing pipeline hooks from the executor of each run and node hooks
from each node op.

## Which Hooks Fire

Kedro-Dagster supports the following hook specifications:

- `after_context_created`: fires once per pipeline run, before any nodes execute
- `after_catalog_created`: fires after the Kedro catalog is built
- `before_pipeline_run`: fires before the pipeline graph begins executing
- `after_pipeline_run`: fires after all nodes in the pipeline have completed
- `on_pipeline_error`: fires when a pipeline run fails or is terminated
  (see [Pipeline-Level Hooks](#pipeline-level-hooks))
- `before_node_run`: fires before each individual node executes
- `after_node_run`: fires after each individual node completes
- `on_node_error`: fires when an individual node raises an exception

## When Hooks Fire in the Dagster Lifecycle

### Pipeline-Level Hooks

Pipeline-level hooks (`before_pipeline_run`, `after_pipeline_run`,
`on_pipeline_error`) fire from the executor, once per run, in the
run worker. The run worker is the process that executes the
execution plan of the run.

- `after_context_created`, `after_catalog_created` and then
  `before_pipeline_run` fire before the first step starts.
- `after_pipeline_run` fires after the last step, when every step succeeded.
  It receives `run_result={}`, because a Dagster job does not return the
  free outputs of the pipeline.
- `on_pipeline_error` fires instead of `after_pipeline_run` when a step
  failed. It receives the error raised in the first failed node. It also
  fires when the run is terminated or the executor raises.
- The `run_params` of these hooks hold the Kedro run params of the job and
  `dagster_run_id`, the ID of the Dagster run.

The executor of a job fires these hooks only when it is wrapped with
[`with_kedro_hooks`](../api/generated/kedro_dagster.execution.with_kedro_hooks.md).
The wrapper takes the Kedro data of the jobs (the run params, the pipeline,
the hook manager and the catalog of each job), which
`KedroProjectTranslator.to_dagster()` returns as
`dagster_code_location.kedro_jobs`:

- A job with an `executor` in `dagster.yml` gets a wrapped executor at
  translation time.
- A job without one uses the executor passed to `dg.Definitions` in
  `definitions.py`. The generated `definitions.py` wraps it:

```python
defs = dg.Definitions(
    ...,
    executor=with_kedro_hooks(default_executor, dagster_code_location.kedro_jobs),
)
```

`JobDefinition.execute_in_process()` always replaces the executor of the job with
Dagster's in-process executor, so the wrapper does not run there. Use
[`kedro_dagster.execute_in_process(job, dagster_code_location.kedro_jobs)`](../api/generated/kedro_dagster.execution.execute_in_process.md)
instead. It takes the same arguments, after the mapping of Kedro jobs, and
fires the same hooks around the run.

Each run whose pipeline hooks fired gets the run tag
`kedro_dagster/pipeline_hooks`. A node op checks this tag and fails with an
error that names both fixes when it is missing. This prevents a run from
executing nodes without its pipeline hooks because the executor is not
wrapped. It is not a security control: anyone who can launch a run can set
the tag.

### Node-Level Hooks

Node-level hooks (`before_node_run`, `after_node_run`, `on_node_error`) are
invoked directly within each node's op execution:

- `before_node_run` fires at the start of each op, before the Kedro node
  function is called.
- `after_node_run` fires after the node function returns successfully.
- `on_node_error` fires when the node function raises an exception, before
  the error propagates to Dagster.

## MLflow Hook Integration

When `kedro-mlflow` is installed, its hooks (`MlflowHook`) integrate
seamlessly with Kedro-Dagster. The MLflow tracking context is established
during `before_pipeline_run` and properly closed during `after_pipeline_run`
or `on_pipeline_error`.

A Dagster run gives one MLflow run. kedro-mlflow sets each run param as a tag
of the MLflow run, including `dagster_run_id`. The dagster-mlflow resource
looks up the MLflow run by this tag, so steps that execute in other processes
log to the same MLflow run.

## Custom Hook Considerations

Custom hooks registered in `settings.py` are automatically picked up by
Kedro-Dagster. The hook manager is initialized from the project settings
and used throughout the Dagster execution.

When writing custom hooks for a Kedro-Dagster project:

- Avoid hooks that depend on `KedroSession` internals, as the session
  lifecycle differs under Dagster.
- Pipeline-level hooks all run in the run worker, so in-memory
  state set in `before_pipeline_run` is available in `after_pipeline_run`
  and `on_pipeline_error`. With an executor that runs steps in other
  processes, such as the multiprocess executor, node-level hooks do not see
  that state.
- Node-level hooks execute within the same process as the node op, so
  in-memory state sharing between `before_node_run` and `after_node_run`
  works as expected.

## Hook Ops and the Failure Sensor of Earlier Releases

Earlier releases fired `before_pipeline_run` and `after_pipeline_run` from two
extra ops in each job (`before_pipeline_run_hook_<job>` and
`after_pipeline_run_hook_<job>`), and `on_pipeline_error` from a run failure
sensor. The sensor ran in the Dagster daemon,
which does not hold the state that hooks such as kedro-mlflow keep in the run
worker. These ops and the sensor are removed.
[How to Upgrade from 0.8](../how-to/upgrade-from-0-8.md) lists the changes a
project needs.

## Runs Whose Run Worker Is Killed

`on_pipeline_error` fires in the run worker. When that process is killed
without raising, for example by an out-of-memory kill, or when run monitoring
marks the run failed after it lost the worker, no pipeline hook fires. A
killed `kedro run` process fires no hook either. The removed sensor ran in the
daemon, so it fired in these cases.

With kedro-mlflow, the MLflow run of such a Dagster run stays `RUNNING`.
[How to Use MLflow](../how-to/use-mlflow.md#mark-mlflow-runs-failed-when-the-run-worker-is-killed)
shows a run failure sensor that marks it failed.

## See also

- [Architecture](architecture.md): how the Kedro-to-Dagster translation works end-to-end
- [How to Configure Logging](../how-to/configure-logging.md): logger setup that interacts with hooks
- [How to Use MLflow](../how-to/use-mlflow.md): MLflow hook integration details
