# Hooks

The values that kedro-dagster passes to Kedro hooks. [Hook Lifecycle](../explanation/hook-lifecycle.md) explains when each hook fires.

## Pipeline hook run_params

`before_pipeline_run`, `after_pipeline_run` and `on_pipeline_error` receive a `run_params` dictionary. It holds the Kedro run params of the job's `kedro_run` resource, with the overrides of the run configuration, and the entries below. A job run is a run of a job declared in `dagster.yml`. An asset run is a run that materializes kedro-dagster assets; its partition entries follow the same rules as those of a job run.

| Entry | Type | Keyed run | Range run | Run with no key | Asset run |
|-------|------|-----------|-----------|-----------------|-----------|
| `partition_key` | `str` or `None` | The key of the run | `None` | `None` | As in a job run with the same tags |
| `partition_range_start` | `str` or `None` | `None` | The first key of the range | `None` | As in a job run with the same tags |
| `partition_range_end` | `str` or `None` | `None` | The last key of the range | `None` | As in a job run with the same tags |
| `dagster_run_id` | `str` | The id of the Dagster run | The id of the Dagster run | The id of the Dagster run | The id of the Dagster run |
| `dagster_backfill_id` | `str` or `None` | The id of the backfill that launched the run, or `None` | The id of the backfill that launched the run, or `None` | The id of the backfill that launched the run, or `None` | The id of the backfill that launched the run, or `None` |
| `pipeline_name` (Kedro 1.0 and 1.1) | `str` | The `pipeline_name` of the job in `dagster.yml` | The `pipeline_name` of the job in `dagster.yml` | The `pipeline_name` of the job in `dagster.yml` | The registered pipelines that hold the selected nodes, joined with `+`, for example `ingest+train` |
| `pipeline_names` (Kedro 1.2 and later) | `list[str]` | A list that holds the `pipeline_name` of the job | A list that holds the `pipeline_name` of the job | A list that holds the `pipeline_name` of the job | The registered pipelines that hold the selected nodes |
| `node_names` | `list[str]` or `None` | The `node_names` filter of the job in `dagster.yml`, or `None` | The `node_names` filter of the job in `dagster.yml`, or `None` | The `node_names` filter of the job in `dagster.yml`, or `None` | The selected nodes, in the topological order of the Kedro pipeline they form |

- A run has a key when it has the `dagster/partition` tag. It is a range run when it has no such tag and has both tags `dagster/asset_partition_range_start` and `dagster/asset_partition_range_end`.
- `dagster_backfill_id` is read from the `dagster/backfill` tag. The entry is always present.
- In an asset run, each selected node reports the first registered pipeline other than `__default__` that holds it, in the order of the pipeline registry, or `__default__` when no other pipeline holds it. Each pipeline is listed once, in the order of the registry. With these values, `run_params` describe the `kedro run --pipelines=... --nodes=...` command that does the same work.
- `run_id` is the id of the Kedro session that the process creates when it loads the code location. Each run that Dagster launches in its own process has its own value, also within a backfill. Runs started with `kedro_dagster.execute_in_process` or `kedro_dagster.materialize` in one Python process share the value of that process. Node hooks receive the `run_id` of the process that executes the step, which differs from the one of the pipeline hooks when each step runs in its own process.
- `kedro_dagster.execute_in_process` and `kedro_dagster.materialize` give the same entries, from the run id, the key and the range tags that they pass to Dagster.
- kedro-mlflow sets each entry that has a value (not `None` and not empty) as a tag of its MLflow run.
