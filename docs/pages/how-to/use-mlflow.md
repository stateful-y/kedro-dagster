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
- [How to Use Dagster Partitions](use-partitions.md): note on hook limitations during backfills
