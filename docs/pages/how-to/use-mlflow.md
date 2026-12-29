# How to Integrate with MLflow

If your Kedro project uses [kedro-mlflow](https://github.com/Galileo-Galilei/kedro-mlflow) for experiment tracking, Kedro-Dagster automatically captures MLflow run information and displays it in the Dagster UI. See the [Kedro-MLflow documentation](https://kedro-mlflow.readthedocs.io/en/stable/) for setting up MLflow tracking in Kedro.

## What happens automatically

When a Kedro node executes within a Dagster context and an active MLflow run is detected, Kedro-Dagster:

1. **Captures run metadata**: Extracts experiment ID, run ID, and tracking URI from the active MLflow run.
2. **Generates run URLs**: Creates clickable links to view the MLflow run in the MLflow UI. With a remote tracking server (`http(s)://`), links point at that server. With a file or database backend (`file://`, `sqlite://`, `postgresql://`, `mysql://`, `mssql://`), they point at the UI configured under `ui` in `mlflow.yml`.
3. **Logs to Dagster**: Records MLflow run information in Dagster logs, run tags, and asset materialization metadata.

No Dagster-specific MLflow code is needed; Kedro-MLflow hooks fire automatically during Dagster runs.

## Configure MLflow for your project

Add an `mlflow.yml` to each environment's configuration directory (`conf/<ENV>/mlflow.yml`). Models and artifacts are tracked via Kedro-MLflow datasets in the catalog:

```yaml
"{namespace}.{variant}.regressor":
   type: kedro_mlflow.io.models.MlflowModelTrackingDataset
   flavor: mlflow.sklearn
   artifact_path: "{namespace}/{variant}/regressor"
```

See the [Example Project](../tutorials/example-project.md#mlflow-integration) for a complete multi-environment MLflow setup with Optuna integration.

## Find the MLflow runs of a partitioned job

kedro-mlflow opens one MLflow run per Dagster run, so a backfill gives one MLflow run per partition key. Each MLflow run gets a tag for every entry of the pipeline hook `run_params` that has a value (not `None` and not empty) (see [Pipeline hook run_params](../reference/hooks.md#pipeline-hook-run_params)):

- `partition_key`: the key of the run. Filter on it in the MLflow UI, for example `tags.partition_key = "2024-03-01"`.
- `dagster_backfill_id`: the id of the backfill that launched the run. The MLflow runs of one backfill share it, so `tags.dagster_backfill_id = "<backfill id>"` finds them together.
- `dagster_run_id`: the id of the Dagster run.

A range run, which covers several partition keys, opens one MLflow run for the whole range. That MLflow run carries the tags `partition_range_start` and `partition_range_end`, the first and the last key of the range, in place of `partition_key`. Search for it with a filter such as `tags.partition_range_start = "2024-03-01"`. See [Process a range of keys in one run](use-partitions.md#process-a-range-of-keys-in-one-run).

## Get the same MLflow run as `kedro run`

Use the in-process executor for jobs that track with kedro-mlflow. With it, the hooks and the nodes of a run share one process, and the MLflow run holds what `kedro run` logs. With an executor that runs each step in its own process, such as the multiprocess executor, the steps still log to the MLflow run of the Dagster run, but the parameters are not flattened, and a node cannot read a model that another node of the run tracked.

```yaml title="conf/base/dagster.yml"
executors:
  sequential:
    in_process: {}

jobs:
  training:
    pipeline:
      pipeline_name: training
    executor: sequential
```

An asset run uses the executor passed to `dg.Definitions` in `definitions.py`. Pass `dg.in_process_executor` there, wrapped with `with_kedro_hooks` (see [How to Configure Custom Executors](configure-executors.md#how-executor-configuration-works)).

## Track a model per partition

A node that runs per key can log a model or metrics into the MLflow run of its Dagster run, so each key gets its own model and metrics:

- `MlflowModelTrackingDataset` and the metric datasets (`MlflowMetricDataset`, `MlflowMetricHistoryDataset`, `MlflowMetricsHistoryDataset`) work on a per-key node with no configuration. They write into the MLflow run of the Dagster run, so the runs of a backfill do not overwrite each other. A metric dataset declared through a dataset factory, such as `"{namespace}.r2_score"`, needs an explicit `key`, for example `key: "{namespace}.r2_score"`: kedro-mlflow sets the key to the entry name only for entries written out in the catalog, and the save otherwise fails with `Metric name cannot be None`.
- A metric dataset whose catalog entry sets a fixed `run_id` writes into that one MLflow run from every key. Loading fails when a per-key node writes it.
- A node that reads a tracked model or a tracked metric must run in the same job as the node that wrote it, because the dataset can only be read in the MLflow run that wrote it. Loading fails when a job holds only one of them.
- A re-execution from failure that runs the reading node without the writing node fails before any node runs, because the re-execution opens a new MLflow run. Re-execute the whole run, with every step.
- A node that reads a tracked model also needs the in-process executor: the model dataset loads the model that the same dataset object saved, so both nodes must run in one process.
- `MlflowArtifactDataset` writes a local file and then uploads it. Mark it with `metadata.run_scoped: true` in the entry itself, not in its nested `dataset` block, whose `metadata` kedro-mlflow drops:

```yaml title="conf/base/catalog.yml"
daily_report:
  type: kedro_mlflow.io.artifacts.MlflowArtifactDataset
  metadata:
    run_scoped: true
  dataset:
    type: pandas.CSVDataset
    filepath: data/08_reporting/daily_report.csv
```

The flag is safe only when the local path of the wrapped file differs per run, or when the runs of a backfill do not execute at the same time. Otherwise two concurrent runs can upload each other's file. The entry above has one local path, so its backfill runs must not execute at the same time. See [Outputs that belong to the run](use-partitions.md#outputs-that-belong-to-the-run).

## Mark MLflow runs failed when the run worker is killed

When the run worker of a Dagster run is killed without raising, for example by an out-of-memory kill, no pipeline hook fires, and the MLflow run that kedro-mlflow opened stays `RUNNING` (see [Hook Lifecycle](../explanation/hook-lifecycle.md#runs-whose-run-worker-is-killed)). To mark it failed, add a run failure sensor of your own to `dg.Definitions(sensors=[...])` in `definitions.py`:

```python
import dagster as dg
import mlflow


@dg.run_failure_sensor
def fail_open_mlflow_runs(context: dg.RunFailureSensorContext) -> None:
    run_id = context.dagster_run.run_id
    runs = mlflow.search_runs(
        filter_string=f"tags.dagster_run_id = '{run_id}' and attributes.status = 'RUNNING'",
        search_all_experiments=True,
        output_format="list",
    )
    for run in runs:
        mlflow.MlflowClient().set_terminated(run.info.run_id, status="FAILED")
```

The sensor runs in the Dagster daemon, so the daemon needs the MLflow tracking URI of the project, for example through `MLFLOW_TRACKING_URI`.

## See also

- [Concepts](../explanation/concepts.md#mlflow-compatibility): how hook preservation enables MLflow compatibility
- [Architecture](../explanation/architecture.md#hook-preservation): details on which hooks fire during Dagster execution
- [How to Use Dagster Partitions](use-partitions.md): partitioned jobs and backfills, which fire every Kedro hook in each run
- [Hook Lifecycle](../explanation/hook-lifecycle.md): when each hook fires, and the runs rejected before the pipeline starts
