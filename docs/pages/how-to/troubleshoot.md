# Troubleshooting

This guide helps you diagnose and resolve common issues when using Kedro-Dagster.

## Common issues

### Logs not appearing in Dagster UI

Make sure you use `kedro_dagster.logging.getLogger` **inside your node functions**:

```python
def process_data(data):
    from kedro_dagster.logging import getLogger
    logger = getLogger(__name__)

    logger.info("This will appear in Dagster UI")
    return processed_data
```

Module-level loggers do not capture the Dagster context. See the [logging guide](configure-logging.md) for details.

### Asset names differ from Kedro names

Kedro-Dagster converts dots (`.`) to double underscores (`__`) in asset names to comply with Dagster's naming requirements:

- **Kedro**: `namespace.my_dataset`
- **Dagster**: `local__namespace__my_dataset`

This is automatic and reversible. See [naming conventions](../explanation/architecture.md#naming-conventions) for details.

### Node op fails because the Kedro pipeline hooks did not run

The node op fails with an error that starts with "The Kedro pipeline hooks". The run executed a node op of a Kedro-Dagster job or asset without firing the Kedro pipeline hooks. There are three causes:

- The job has no `executor` in `dagster.yml`, and the executor passed to `dg.Definitions` in `definitions.py` is not wrapped. Pass `executor=with_kedro_hooks(executor, dagster_code_location.kedro_runs)`, with `with_kedro_hooks` imported from `kedro_dagster`.
- The job was run with `job.execute_in_process()`, which always uses Dagster's in-process executor. Call `kedro_dagster.execute_in_process(job, dagster_code_location.kedro_runs)` instead.
- The assets were materialized with `dagster.materialize()`, which always uses Dagster's in-process executor. Call `kedro_dagster.materialize(assets, dagster_code_location.kedro_runs)` instead.

See [Hook Lifecycle](../explanation/hook-lifecycle.md#pipeline-level-hooks).

### UI not reflecting configuration changes

1. Stop the Dagster development server.
2. Restart with `kedro dagster dev --env <ENV>`.
3. Hard-refresh your browser (Ctrl+Shift+R or Cmd+Shift+R).

Some configuration changes require a full server restart and are not hot-reloaded.

### `kedro dagster list defs` fails and prints no error

When the definitions of the project fail to load, `kedro dagster list defs` exits with the code of `dg list defs`, which prints no error. Import `definitions.py` with the `KEDRO_ENV` that the command sets, to see the error:

```bash
KEDRO_ENV=<ENV> python -c "import <package_name>.definitions"
```

`<package_name>` is the package under `src/`. A common cause is an environment variable that a configuration file reads with `${oc.env:...}` and that the shell does not set.

### `InterpolationKeyError` when loading `dagster.yml`

```text
InterpolationKeyError: Interpolation key 'WAREHOUSE_USER' not found
    full_key: executors.pipeline_docker.docker_executor.container_kwargs.environment[0]
```

Or, with the `oc.env` prefix:

```text
UnsupportedInterpolationType: Unsupported interpolation type oc.env
```

Environment variables are **not** interpolated in `dagster.yml`. Kedro's `OmegaConfigLoader` clears the `oc.env` resolver and re-enables it only for the `credentials` config key, so `${MY_VAR}` and `${oc.env:MY_VAR}` both raise there.

Move the variable reference into `credentials.yml`, and forward the variable into containers with bare names under `env_vars`:

```yaml
executors:
  pipeline_docker:
    docker_executor:
      image: registry.example.com/my-project:latest
      env_vars:
        - WAREHOUSE_USER
        - WAREHOUSE_PASSWORD
```

See [How to Pass Database Credentials](pass-credentials.md).

### `'environment' cannot be used in 'container_kwargs'`

```text
Exception: 'environment' cannot be used in 'container_kwargs'. Use the 'env_vars' config key instead.
```

`dagster-docker` rejects this key outright. `container_kwargs` is applied *after* the container environment is assembled, so an `environment` entry would overwrite the variables Dagster injects to track the run (`DAGSTER_RUN_JOB_NAME`, `DAGSTER_RUN_STEP_KEY`).

Use `env_vars` instead:

```yaml
# Rejected
container_kwargs:
  environment:
    - "WAREHOUSE_USER=analytics"

# Correct
env_vars:
  - WAREHOUSE_USER
```

`image` and `network` are rejected inside `container_kwargs` for the same reason, so use the `image` and `networks` config keys. See [How to Pass Database Credentials](pass-credentials.md).

### Executor requires a package that is not installed

```text
Executor 'dask' uses 'dask_executor', which is provided by the 'dagster_dask' module.
That module is not installed. Install it with `pip install dagster-dask`.
```

Executors other than `in_process` and `multiprocess` come from separate Dagster packages. Install the one named in the message. The full key-to-package table is in the [Configuration Reference](../reference/configuration.md#executor-key-naming).

## Partitioned runs that fail

Each entry below starts with the start of the error message. A run that fails before the pipeline starts fires no Kedro pipeline hook: see [Launches Rejected Before the Pipeline Starts](../explanation/hook-lifecycle.md#launches-rejected-before-the-pipeline-starts).

### A partitioned job or asset runs with no partition key

```text
Job 'daily_sales' runs once per partition key of its partition definition (...), and this run has no partition key.
```

Or, for assets:

```text
The assets 'clean_sales' (...) run once per partition key of their partition definition, and this run has no partition key.
```

Dagster accepts a launch of a partitioned job or asset with no key, for example from the launchpad with no partition selected or from a sensor whose `RunRequest` has no `partition_key`. Launch the run with a partition key, or launch a backfill of its keys. In a script, pass `partition_key` to `kedro_dagster.execute_in_process` or `kedro_dagster.materialize`. See [Run one key](use-partitions.md#run-one-key).

### A selection mixes partition groups

```text
The selection holds assets of more than one partition group, which cannot run in one run (...).
```

The selected assets have different partition definitions, or some have a key and others have none. One run cannot give each of them the key it needs. Launch the selection as one asset backfill, which Dagster splits into runs in dependency order. When the message says so, launch one asset backfill per group: Dagster refuses a backfill by key whose root assets have different partition definitions. See [Node translation](../explanation/architecture.md#node-translation).

### A range of keys cannot run in one run

```text
The run covers the keys '2024-03-01' to '2024-03-10'
```

The run has the range tags `dagster/asset_partition_range_start` and `dagster/asset_partition_range_end`, and its nodes cannot run over that range. The rest of the message names each cause and its fix:

- Nodes that run with no key: launch the run with no range tags.
- A definition with no time window: launch one run per key.
- A key that is not a key of the definition, or a start after the end: give two keys of the definition, the earlier one first.
- A node without the tag `kedro_dagster.range`, or a range longer than `max_keys_per_run`: launch one run per key or a shorter range, or tag the nodes. See [Process a range of keys in one run](use-partitions.md#process-a-range-of-keys-in-one-run).

### A node reads partitions that are missing

```text
Node 'compute_weekly' reads 7 partition(s) of 'daily_sales' for the run key '2024-03-04', and 2 of them are missing: ...
```

The run needs partitions of an input that were not written. Write these partitions first, for example with a backfill of the upstream job, or set `allow_missing_partitions: true` in the catalog entry of the input to read only the partitions that exist.

```text
Node 'compute_revenue' reads no partition of 'prices' for the run key '...': the partition mapping selects none.
```

The `partition_mapping` of the input maps the key of the run to no key of the input. Map the key under `partition_mapping`, or set `allow_missing_partitions: true`. See [Read the days of a week](use-partitions.md#read-the-days-of-a-week) and [Read static keys that have other names](use-partitions.md#read-static-keys-that-have-other-names).

### A node returns other keys than the run's

```text
Node 'clean' returned the keys '2024-03-02' for 'clean_sales', but the run for the key '2024-03-01' writes exactly that key.
```

In a run with a key, a node that writes a partitioned dataset returns a dictionary whose only key is the key of the run. Take the key from the dictionary that the node reads, or from the partition parameter. In a range run, the message starts with `Node '...' returned N keys for '...'`, and the node returns one entry per key of the range. See [Write the nodes](use-partitions.md#write-the-nodes).

### A run with no key returns keys that the definition does not hold

```text
Node 'split' returned the keys 'p9' for 'parts', which are not keys of its partition definition (static 'p1', 'p2'). Return only keys of the definition.
```

In a run with no key, a node that writes a dataset with a static or time-window definition returns only keys of that definition. A time-window definition holds the key of a period once the period has ended: a run on 2024-03-05 cannot write the key `2024-03-05` of a daily definition. Under `kedro run`, the dataset writes every key it is given. See [Write every key from a job with no key](use-partitions.md#write-every-key-from-a-job-with-no-key).

### A partition key leads outside the dataset path

```text
The partition keys '../other' of 'parts' are absolute paths, have a '..' segment or contain a control character such as a tab, so they can be stored outside the dataset path. Use keys that name a location under the path.
```

A partition is stored at the dataset `path` joined with its key. In every Dagster run, kedro-dagster rejects a key that is an absolute path, has a `..` segment or contains a control character such as a tab or a newline, before any partition is read or written. Keys with `/` that name a sub-folder are accepted. For a dynamic definition, delete the key from the definition in the Dagster UI, and correct the node or the sensor that added it.

### An in-memory value is missing on another host

```text
No value of the in-memory dataset 'features' is stored at '...'. The step that writes it stores the value under `memory_storage.base_path` of dagster.yml, or under the storage folder of the Dagster instance when it is not set.
```

The executor runs the steps on other hosts or containers, and the step that reads the value cannot reach the storage where the writing step stored it. Set `memory_storage.base_path` in `dagster.yml` to storage that every step of the run can reach, for example an `s3://` path. See [Memory storage](../reference/configuration.md#memory-storage).

### A re-execution runs part of the nodes linked by an MLflow tracking dataset

```text
This re-execution runs 'evaluate' but not 'train', of the nodes 'evaluate', 'train' that a kedro-mlflow tracking dataset links.
```

A `MlflowModelTrackingDataset`, or a metric dataset with no `run_id`, can only be read in the MLflow run that wrote it, and a re-execution opens a new MLflow run. Re-execute the whole run, with every step, in place of a re-execution from failure. See [Track a model per partition](use-mlflow.md#track-a-model-per-partition).

### A node cannot load a tracked MLflow model

```text
To load from a given model_uri, you must either: ...
```

kedro-mlflow raises this when a node reads a `MlflowModelTrackingDataset` in another process than the node that saved it: the dataset loads the model that the same dataset object saved. The multiprocess executor, and every executor that runs each step in its own process, gives this error. Set the in-process executor for that job. See [Get the same MLflow run as `kedro run`](use-mlflow.md#get-the-same-mlflow-run-as-kedro-run).

## Projects that fail to load

kedro-dagster checks the partition groups, the mappings and the range settings when the project loads, before Dagster sees any job. Each entry below starts with the start of the error message. [Understand the load-time errors](use-partitions.md#understand-the-load-time-errors) lists them in one table. The last entry, on catalog entries, covers errors whose first words come from Kedro.

### `Job '...' cannot run with one partition key`

The job holds nodes of several groups: nodes of different partition definitions, or nodes with a key and nodes with no key. The message lists each group with its nodes. Put each group in its own job, for example with `to_outputs` and `from_inputs`, `node_names`, or one Kedro pipeline per group. A tag added next to another tag does not narrow the job. See [Split one Kedro pipeline into jobs](use-partitions.md#split-one-kedro-pipeline-into-jobs).

### `Job '...' holds '...' but not '...'`

The job holds part of a set of nodes linked by a dataset that is not persisted, such as an in-memory dataset. Add the missing nodes to the job, or persist the dataset that links them. For a kedro-mlflow tracking dataset, put its writer and its readers in one job. See [Pass a value in memory to the next node](use-partitions.md#pass-a-value-in-memory-to-the-next-node).

### `The assets of these sets of nodes depend on each other through`

Two sets of linked nodes read each other's persisted datasets, so they are built as one asset, and they have different partition definitions. Give the nodes of those sets one partition definition, or persist the dataset that links the nodes of one set. See [Node translation](../explanation/architecture.md#node-translation).

### `Nodes linked by datasets that are not persisted`

Nodes that must run in one run, because a dataset that is not persisted links them, have different partition definitions. Persist the linking datasets, or give the nodes one partition definition. See [Pass a value in memory to the next node](use-partitions.md#pass-a-value-in-memory-to-the-next-node) and [Nodes linked by datasets that are not persisted](../explanation/architecture.md#nodes-linked-by-datasets-that-are-not-persisted).

### `Node '...' is linked to nodes that run per key`

A linked node writes a partitioned dataset but has no partitioned input and no partition parameter to take its key from. Persist the linking dataset, or give the node a partitioned input or a partition parameter such as `params:partition_key`. See [Pass a value in memory to the next node](use-partitions.md#pass-a-value-in-memory-to-the-next-node).

### `Node '...' writes datasets with different partition definitions`

A node writes two partition definitions, and a run has one key. Split the node. See [Write two partitioned datasets](use-partitions.md#write-two-partitioned-datasets).

### `Node '...' declares '...' and reads datasets with different partition definitions`

A node that declares a partition parameter and writes no partitioned dataset reads two partition definitions, so it has no single key. Split the node, or remove the partition parameter so that it runs once with no key. See [Pass the partition key to a node](use-partitions.md#pass-the-partition-key-to-a-node).

### `Node '...' runs per key (...) and writes '...', which is persisted and not partitioned`

Each run of a backfill would overwrite the output. Partition the output, write it from a node that runs with no key, or set `metadata.run_scoped: true` when each run writes its own copy. See [Outputs that belong to the run](use-partitions.md#outputs-that-belong-to-the-run).

### Partition mapping errors

Each message below starts with `Node '...' runs per key of ..., and reads '...' (...)`, which names the node, its partition definition, the dataset it reads and the definition of that dataset. The headings give the text that follows.

#### `. The two definitions differ and no mapping can apply to this read`

The node writes no partitioned dataset, and a mapping is keyed by a dataset that the reading node writes, so no mapping can be declared for this read. Give the node a partitioned output, or move the read to a job with no key. See [Read every key from a job with no key](use-partitions.md#read-every-key-from-a-job-with-no-key).

#### `. The two ... definitions differ, so declare a mapping for`

The two definitions are of the same kind (two static or two dynamic definitions) and have different keys. Declare a mapping for the dataset that the node writes under `partition_mapping` in the catalog entry of the dataset it reads. See [Read static keys that have other names](use-partitions.md#read-static-keys-that-have-other-names).

#### `. Reading a ... dataset per key of a ... definition is not supported`

The two definitions are of different kinds, for example a static dataset read per day. Read the dataset from a collector, a node that runs with no key, and write the output from a writer of all keys. See [Read every key from a job with no key](use-partitions.md#read-every-key-from-a-job-with-no-key) and [Write every key from a job with no key](use-partitions.md#write-every-key-from-a-job-with-no-key).

#### `with different partition mappings for the datasets it writes`

The node writes several partitioned datasets, and the dataset it reads declares a different mapping for each of them. A node reads one set of keys per run. Declare the same mapping for each of its partitioned outputs. See [Write two partitioned datasets](use-partitions.md#write-two-partitioned-datasets).

#### `with ..., which needs two time-window definitions` (or `two static definitions`, or `two definitions of the same kind`)

The declared mapping does not fit the kinds of the two definitions: a `TimeWindowPartitionMapping` needs two time-window definitions, a `StaticPartitionMapping` needs two static definitions, and an `IdentityPartitionMapping` needs two definitions of the same kind. Declare a mapping that fits, or remove it to use the default. See [Read static keys that have other names](use-partitions.md#read-static-keys-that-have-other-names).

#### `with ... between two different time-window definitions. Use a TimeWindowPartitionMapping.`

An `IdentityPartitionMapping` maps a key to the same key, so it cannot join two different time-window definitions, such as a daily and a weekly one. Declare a `TimeWindowPartitionMapping`, or remove the mapping: between two time-window definitions the default reads the periods that overlap the key. See [Read the days of a week](use-partitions.md#read-the-days-of-a-week).

#### `with a mapping that sets allow_nonexistent_upstream_partitions`

kedro-dagster does not use this field of `TimeWindowPartitionMapping`. Remove it, and set `allow_missing_partitions: true` in the catalog entry of the dataset that is read. See [Read the previous day](use-partitions.md#read-the-previous-day).

#### `across two time zones`

The two time-window definitions have different time zones. Give both definitions the same `timezone`. See [Read the days of a week](use-partitions.md#read-the-days-of-a-week).

#### `with a StaticPartitionMapping that names keys that do not exist`

The mapping names keys that the definition of the read dataset, or of the node, does not hold. The message lists them. Correct the keys of the mapping. See [Read static keys that have other names](use-partitions.md#read-static-keys-that-have-other-names).

#### `. The key '...' selects no key of '...'`

With two static definitions, a key of the node maps to no key of the read dataset. The message lists every such key. With several keys it reads `The keys '...', '...' select no key of '...'`. Map each of them under `partition_mapping`, or set `allow_missing_partitions: true` in the catalog entry of the read dataset. See [Read static keys that have other names](use-partitions.md#read-static-keys-that-have-other-names).

### `Nodes '...' and '...' are built into one asset`

Two nodes of one asset read one dataset with different partition mappings. Declare one mapping, or persist the dataset that links the nodes. See [Pass a value in memory to the next node](use-partitions.md#pass-a-value-in-memory-to-the-next-node).

### `The asset of the nodes linked to '...' is a Dagster graph named`

The asset of linked nodes is named after the first node of the set, with the suffix `_set`. That name is also the Dagster name of a node, or of a dataset that a translated node reads and no translated node writes. The message names the node or the dataset. Rename it, or rename the first node of the set. See [Understand the load-time errors](use-partitions.md#understand-the-load-time-errors).

### `Node '...' declares 'params:...', a partition parameter, but`

The partition parameter is not in the Kedro parameters. Add it to `parameters.yml`, with the value that `kedro run` uses. See [Pass the partition key to a node](use-partitions.md#pass-the-partition-key-to-a-node).

### `Node '...' declares 'params:...' and runs per key of`

The node declares the start or the end parameter, and its definition has no time window. Remove the parameter from the node's inputs, or use a time-window definition. See [Receive the bounds of a time window](use-partitions.md#receive-the-bounds-of-a-time-window).

### `Node '...' carries the tag 'kedro_dagster.range'`

A node that opts in to range runs runs with no key, has a definition with no time window, or declares the key parameter, which has no single value in a range run. Remove the tag, or read the window from the start and end parameters. See [Process a range of keys in one run](use-partitions.md#process-a-range-of-keys-in-one-run).

### `` `range_runs.nodes` names the node '...' ``

An entry under `range_runs.nodes` in `dagster.yml` names a node that no registered pipeline holds, or a node that does not carry the tag `kedro_dagster.range`. Use the full Kedro node name, add the tag, or remove the entry. See [Process a range of keys in one run](use-partitions.md#process-a-range-of-keys-in-one-run) and [Range runs](../reference/configuration.md#range-runs).

### A catalog entry cannot be built

```text
CSVDataset.__init__() got an unexpected keyword argument 'save_ags'. Did you mean 'save_args'?.
Dataset 'summary' must only contain arguments valid for the constructor of 'kedro_datasets.pandas.csv_dataset.CSVDataset'.
```

```text
Dataset 'daily_sales' cannot be built. Failed to instantiate partitions definition 'DailyPartitionsDefinition' with config: {'start_dte': '2024-01-01'}: ...
```

A node of a translated pipeline reads or writes a dataset whose catalog entry exists and cannot be built: an unknown argument, a misspelled class, or a `partition` or `partition_mapping` block that is not supported or holds a wrong argument. The message names the dataset. Correct the entry in `catalog.yml`. A name with no catalog entry gives no error: it is an in-memory dataset.

```text
The catalog entry of 'archive' cannot be built. Only nodes of pipelines that are not translated use it ('export', 'publish'), so the project still loads. ...
```

This is a warning. No job of `dagster.yml` uses a pipeline that holds these nodes, so loading succeeds. Correct the entry before you declare a job for them. With kedro-mlflow, an entry whose dataset cannot be created fails loading in this case too, because its hook builds every entry of the catalog.

## Debugging guide

When encountering an issue, follow this systematic approach:

### 1. Check logs

- **Terminal output**: Look for error messages and stack traces where you ran `kedro dagster dev`.
- **Dagster UI logs**: Navigate to the failed run, click the failed op/asset, and check the "Logs" tab.

### 2. Verify configuration

```bash
# Check YAML syntax
python -c "import yaml; yaml.safe_load(open('conf/local/dagster.yml'))"

# Verify Kedro project loads
kedro run --dry-run --env local

# See what Dagster sees
kedro dagster list defs --env local
```

### 3. Test in isolation

```bash
# Bypass Dagster to isolate Kedro issues
kedro run --env local

# Test a single node
kedro run --node=<node_name> --env local
```

Or use the Dagster UI to materialize a single asset and check if the issue is pipeline-wide or asset-specific.

### 4. Search GitHub Issues

Search [Kedro-Dagster Issues](https://github.com/stateful-y/kedro-dagster/issues) for similar problems.

If not found, [open a new issue](https://github.com/stateful-y/kedro-dagster/issues/new) with:

- Versions: `kedro --version`, `dagster --version`, `pip show kedro-dagster`
- Minimal reproducible example
- Error message and stack trace
- Configuration files (sanitized)

## See also

- [How to Configure Logging](configure-logging.md): logger setup and common logging pitfalls
- [Architecture](../explanation/architecture.md): understanding the Kedro-to-Dagster translation
- [CLI Reference](../reference/cli.md): available commands and options

## Still need help?

- **Documentation**: [Full documentation](../../index.md)
- **Community**: [Kedro Slack](https://slack.kedro.org/)
- **Discussions**: [GitHub Discussions](https://github.com/stateful-y/kedro-dagster/discussions)
- **Bug reports**: [GitHub Issues](https://github.com/stateful-y/kedro-dagster/issues)
