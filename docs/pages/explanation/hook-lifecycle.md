# Hook Lifecycle

How Kedro hooks are preserved across the Dagster execution boundary.

## Overview

Kedro's hook system provides extension points at key moments in a pipeline
run: before and after context creation, catalog creation, pipeline execution,
node execution, and dataset loads and saves. Kedro-Dagster preserves this hook
system. The executor of each run fires the pipeline hooks, each node op fires
the node hooks, and the IO managers fire the dataset hooks. This holds in job
runs and in asset runs.

## Which Hooks Fire

Kedro-Dagster supports the following hook specifications:

- `after_context_created`: fires once per run, before any node executes
- `after_catalog_created`: fires after the Kedro catalog is built
- `before_pipeline_run`: fires once per run, before the first node executes
- `after_pipeline_run`: fires once, after all nodes of the run have completed
- `on_pipeline_error`: fires once, in place of `after_pipeline_run`, when the
  run fails or is terminated (see [Pipeline-Level Hooks](#pipeline-level-hooks))
- `before_node_run`: fires before each node executes
- `after_node_run`: fires after each node completes
- `on_node_error`: fires when a node raises an exception
- `before_dataset_loaded` and `after_dataset_loaded`: fire around each load of
  a node input
- `before_dataset_saved` and `after_dataset_saved`: fire around each save of a
  node output

## When Hooks Fire in the Dagster Lifecycle

### Pipeline-Level Hooks

Pipeline-level hooks (`before_pipeline_run`, `after_pipeline_run`,
`on_pipeline_error`) fire from the executor, once per run, in the
run worker. The run worker is the process that executes the
execution plan of the run.

- `after_context_created`, `after_catalog_created` and then
  `before_pipeline_run` fire before the first step starts.
- Then exactly one of `after_pipeline_run` or `on_pipeline_error` fires.
- `after_pipeline_run` fires after the last step, when every step succeeded.
  It receives `run_result={}`, because a Dagster job does not return the
  free outputs of the pipeline.
- `on_pipeline_error` fires when a step failed. It also fires when the run
  is terminated or the executor raises. A step can run in another process, so
  the hook receives an exception rebuilt from the Dagster failure event of the
  first failed step. It has the class name and the message of the error raised
  in the node, but not its class. `kedro_dagster.execute_in_process` and
  `kedro_dagster.materialize` with `raise_on_error=True` pass the exception
  that Dagster raises.

The executor of a run fires these hooks only when it is wrapped with
[`with_kedro_hooks`](../api/generated/kedro_dagster.execution.with_kedro_hooks.md).
The wrapper takes a [`KedroRuns`](../api/generated/kedro_dagster.execution.KedroRuns.md)
object, which holds the Kedro data of the jobs and of the assets of the code
location (the run params, the pipelines, the hook manager and the catalog).
`KedroProjectTranslator.to_dagster()` returns it as
`dagster_code_location.kedro_runs`:

- A job with an `executor` in `dagster.yml` gets a wrapped executor at
  translation time.
- A job without one, and every asset run, uses the executor passed to
  `dg.Definitions` in `definitions.py`. The generated `definitions.py`
  wraps it:

```python
defs = dg.Definitions(
    ...,
    executor=with_kedro_hooks(default_executor, dagster_code_location.kedro_runs),
)
```

### Asset Runs

A run launched from the asset page, an asset backfill, a sensor or declarative
automation materializes kedro-dagster assets through the same wrapped
executor, and fires the same hooks as a job run. The wrapper reads the
selected Kedro nodes from the steps of the run and builds the Kedro pipeline
from them. `run_params["node_names"]` lists these nodes, and the pipeline name
entry names, for each of them, the first registered pipeline other than
`__default__` that holds it, or `__default__` when there is none. A step of an asset that
kedro-dagster did not build, such as a hand-written `@dg.asset` in the same
selection, runs with no node hook. A run that selects no kedro-dagster asset
fires no Kedro hook.

### Runs in Process

`JobDefinition.execute_in_process()` and `dagster.materialize()` always replace
the executor with Dagster's in-process executor, so the wrapper does not run
there. Use these helpers instead:

- [`kedro_dagster.execute_in_process(job, dagster_code_location.kedro_runs)`](../api/generated/kedro_dagster.execution.execute_in_process.md)
  in place of `job.execute_in_process()`.
- [`kedro_dagster.materialize(assets, dagster_code_location.kedro_runs)`](../api/generated/kedro_dagster.execution.materialize.md)
  in place of `dagster.materialize()`.

They take the same arguments as the Dagster functions, after the `KedroRuns`
object, and fire the same hooks around the run.

Each run whose pipeline hooks fired gets the run tag
`kedro_dagster/pipeline_hooks`. A node op checks this tag and fails when it
is missing, with an error that says the pipeline hooks did not run and names
`with_kedro_hooks`, `execute_in_process` and `materialize`. This prevents a
run from executing nodes without its pipeline hooks because the executor is
not wrapped or a Dagster function was called directly. It is not a security
control: anyone who can launch a run can set the tag.

### The run_params of the Pipeline Hooks

The `run_params` of the pipeline hooks hold the Kedro run params of the job
and these entries:

- `partition_key`, or `partition_range_start` and `partition_range_end` in a
  range run, read from the tags of the run
- `dagster_run_id`, the id of the Dagster run
- `dagster_backfill_id`, the id of the backfill that launched the run
- the pipeline name entry, `pipeline_name` up to Kedro 1.1 and
  `pipeline_names` from Kedro 1.2 on, as `KedroSession.run` gives it
- `node_names`, the nodes of an asset run

[Pipeline hook run_params](../reference/hooks.md#pipeline-hook-run_params)
gives the type and the value of each entry in each kind of run.

`run_id` is the id of the Kedro session that the process creates when it loads
the code location. The process of each run loads it again, so each run has its
own `run_id`, and the runs of a backfill have different ones. Runs started with
`kedro_dagster.execute_in_process` or `kedro_dagster.materialize` run in the
calling process, so they share the `run_id` of that process. The runs of a
backfill share the entry `dagster_backfill_id`. Node hooks receive the
`run_id` of the process that executes the step: with an executor that runs
each step in its own process, such as the multiprocess executor, it differs
from the `run_id` of the pipeline hooks. Use `dagster_run_id` to identify a
run.

### Launches Rejected Before the Pipeline Starts

The wrapper checks each run before it fires `before_pipeline_run`. It fails
the run when:

- the job or a selected asset has a partition definition and the run has no
  key and no range
- the selection holds assets of more than one partition group
- the run has range tags that its nodes cannot run (see
  [Process a range of keys in one run](../how-to/use-partitions.md#process-a-range-of-keys-in-one-run))
- the run is a re-execution that runs some but not all nodes linked by a
  kedro-mlflow tracking dataset (see
  [Track a model per partition](../how-to/use-mlflow.md#track-a-model-per-partition))

No pipeline hook fires for such a run: not `before_pipeline_run`, not
`after_pipeline_run` and not `on_pipeline_error`. The pipeline never started,
as with a `kedro run` whose pipeline name is unknown. The run fails in Dagster
with the message, so Dagster's run failure alerting, such as a run failure
sensor or an alert policy, is the way to see it.

`kedro_dagster.execute_in_process` and `kedro_dagster.materialize` check their
arguments and raise the same message before Dagster creates a run, whatever
`raise_on_error` says. No run is recorded in the instance, so a script that
runs against a shared instance shows the error in its own output only.

### Node-Level Hooks

Node-level hooks (`before_node_run`, `after_node_run`, `on_node_error`) are
invoked directly within each node's op execution, in job runs and in asset
runs, with or without a partition key:

- `before_node_run` fires at the start of each op, before the Kedro node
  function is called.
- `after_node_run` fires after the node function returns successfully.
- `on_node_error` fires when the node function raises an exception, before
  the error propagates to Dagster.

### Dataset Hooks

The Kedro IO managers fire the dataset hooks with the node that loads or
saves the dataset, for every node of a job run or an asset run:
`before_dataset_loaded` and `after_dataset_loaded` in `load_input`, and
`before_dataset_saved` and `after_dataset_saved` in `handle_output`. When a
node raises, its outputs are not saved, so no save hook fires for them. A
`MemoryDataset`, or a dataset absent from the catalog, has no Kedro IO manager
and fires no dataset hook.

## MLflow Hook Integration

When `kedro-mlflow` is installed, its hooks (`MlflowHook`) work with
Kedro-Dagster with no extra code. kedro-mlflow opens an MLflow run in
`before_pipeline_run` and closes it in `after_pipeline_run` or
`on_pipeline_error`.

A Dagster run gives one MLflow run, so a backfill gives one MLflow run per
key, or per range. kedro-mlflow sets each run param as a tag of the MLflow
run, including `dagster_run_id`, `partition_key` and `dagster_backfill_id`.
The dagster-mlflow resource looks up the MLflow run by the `dagster_run_id`
tag, so steps that execute in other processes log to the same MLflow run.
[How to Use MLflow](../how-to/use-mlflow.md) shows how to find these runs.

## Custom Hook Considerations

Custom hooks registered in `settings.py` are automatically picked up by
Kedro-Dagster. The hook manager is initialized from the project settings
and used throughout the Dagster execution.

When writing custom hooks for a Kedro-Dagster project:

- Avoid hooks that depend on `KedroSession` internals, as the session
  lifecycle differs under Dagster.
- Pipeline-level hooks all run in the run worker, so in-memory
  state set in `before_pipeline_run` is available in `after_pipeline_run`
  and `on_pipeline_error`.
- With an executor that runs each step in its own process, such as the
  multiprocess executor, node-level and dataset hooks run in the step
  processes and do not see the state that pipeline-level hooks keep in
  memory. With kedro-mlflow, the dagster-mlflow resource reopens the MLflow
  run in each step process, but the parameters that kedro-mlflow logs are not
  flattened as they are with the in-process executor. The in-process
  executor gives the result of `kedro run`.
- In `on_pipeline_error`, compare the class name of the error,
  `type(error).__name__`, not its class: `isinstance` checks against the
  class raised in the node fail, because the error is rebuilt from the
  Dagster failure event.
- Node-level hooks execute within the same process as the node op, so
  in-memory state sharing between `before_node_run` and `after_node_run`
  works as expected.
- Read the partition key with `run_params.get("partition_key")`, not from a
  Dagster API, so that the hook also works with `kedro run`, whose
  `run_params` have no such entry.

## Hook Ops and the Failure Sensor of Earlier Releases

Earlier releases fired `before_pipeline_run` and `after_pipeline_run` from two
extra ops in each job (`before_pipeline_run_hook_<job>` and
`after_pipeline_run_hook_<job>`), and `on_pipeline_error` from a run failure
sensor. The sensor ran in the Dagster daemon,
which does not hold the state that hooks such as kedro-mlflow keep in the run
worker. Asset runs fired no pipeline hook. These ops and the sensor are
removed.
[How to Upgrade from 0.8](../how-to/upgrade-from-0-8.md) lists the changes a
project needs.

## Runs Whose Run Worker Is Killed

`on_pipeline_error` fires in the run worker. When that process is killed
without raising, for example by an out-of-memory kill, or when run monitoring
marks the run failed after it lost the worker, no pipeline hook fires. The
same holds for asset runs. A killed `kedro run` process fires no hook either.
The removed sensor ran in the daemon, so it fired in these cases.

With kedro-mlflow, the MLflow run of such a Dagster run stays `RUNNING`.
[How to Use MLflow](../how-to/use-mlflow.md#mark-mlflow-runs-failed-when-the-run-worker-is-killed)
shows a sensor that marks it failed.

## See also

- [Architecture](architecture.md): how the Kedro-to-Dagster translation works end-to-end
- [Pipeline hook run_params](../reference/hooks.md#pipeline-hook-run_params): the entries that the pipeline hooks receive
- [How to Configure Logging](../how-to/configure-logging.md): logger setup that interacts with hooks
- [How to Use MLflow](../how-to/use-mlflow.md): MLflow hook integration details
