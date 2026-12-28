# Data Flow

How data flows between Kedro nodes when executed through Dagster.

## Catalog Resolution

When a Kedro project runs under Dagster, the Kedro catalog is resolved at the
start of each pipeline run. Each catalog entry maps to a Dagster asset or
to a value that passes between the steps of a run, depending on whether the
dataset is persisted or not.

Kedro-Dagster translates catalog entries into Dagster IO managers that handle
loading and saving. Persisted datasets (e.g., `CSVDataset`, `ParquetDataset`)
are backed by Dagster assets. A `MemoryDataset`, or a dataset absent from the
catalog, is not an asset: its value goes from the op that writes it to the ops
that read it through `kedro_memory_io_manager`, described below.

## IO Manager Integration

For each persisted dataset, Kedro-Dagster creates a Dagster IO manager that
delegates `load` and `save` calls to the underlying Kedro dataset
implementation. This keeps the Kedro dataset API intact while gaining Dagster's
asset lineage tracking and materialization history.

### In-memory values

Kedro keeps the value of a `MemoryDataset` in memory for one run. Under
Dagster, each step of a run can run in its own process, as with the
multiprocess executor, so the value has to be stored between the step that
writes it and the steps that read it. Kedro-Dagster registers its own IO
manager for these values, under the resource key `kedro_memory_io_manager`.
The `io_manager` resource of a `definitions.py` does not replace it.

The IO manager stores each value as a pickle file at
`<base_path>/<run id>/<step key>/<output name>.pickle`. The path ignores
partition keys and ranges, because one run covers one key or one range. Only
the steps of the run that wrote a value read it, and a run re-executed from a
failure reads the values of the run it re-executes, which Dagster gives to the
step.

The base path comes from `memory_storage.base_path` in `dagster.yml`. It
accepts a local folder or an fsspec URL such as `s3://bucket/tmp`. With no
value, the values are stored under the storage folder of the Dagster instance.
That folder is enough when every step runs on the same host. An executor whose
steps run on other hosts or containers (the Docker, Kubernetes and Celery
executors, or Dask with a remote scheduler) needs a base path that every step
can reach. Without one, a reading step fails with a message that names the
dataset, the path it looked up and `memory_storage.base_path`. See
[Memory storage](../reference/configuration.md#memory-storage) for the
settings, including credentials for remote storage.

These values are not assets. They have no asset page and no materialization
history, and Kedro-Dagster does not delete them when the run ends.

## Parameter Handling

Kedro parameters (`params:` and `parameters`) are op configuration. When the
project loads, each node op gets a configuration schema with one field per
parameter input, at `ops.<node>.config`, whose default is the value that the
Kedro configuration loader resolves. A run can override a field in its run
configuration, for example from the Launchpad. When the op runs, it merges the
configuration into the node inputs, so the node receives its parameters as it
does with `kedro run`.

In a run with a partition key, the op then replaces the partition parameters
with the run's key and the bounds of its time window. It replaces them as exact
inputs, inside a parameter group the node takes, and inside the whole
`parameters` dictionary, and it adds no entry that the Kedro parameters do not
define. The run's key takes precedence over a value in the run configuration.
In a run with no key, the parameters keep their configured values. See
[Pass the partition key to a node](../how-to/use-partitions.md#pass-the-partition-key-to-a-node).

## Nothing Assets

Some Kedro nodes produce side effects without returning data (e.g., sending
emails, triggering external processes). Kedro-Dagster represents these
outputs using `DagsterNothingDataset`, which returns a sentinel value and
maps to Dagster's `Nothing` type.

A `DagsterNothingDataset` acts in two ways:

- Inside one run, the nodes that read a nothing output wait for the node that
  writes it, and receive no data.
- Across runs, it gives a dependency with no data between the asset of its
  writer and the assets of its readers. The asset of the marker carries the
  partition definition of its writer's set, and its readers' assets depend on
  it with Dagster's default partition mapping.

Unlike a `MemoryDataset`, a marker does not link its writer and its readers
into one job or one asset definition. It carries no value, so its readers
need nothing from the run of its writer. A job or an asset that holds only a
reader of the marker loads and runs.

## Partitioned Datasets

`DagsterPartitionedDataset` bridges Kedro's partitioned dataset concept with
Dagster's partitions framework. Its `partition` entry is a Dagster partition
definition:

- a static definition, a fixed list of keys such as regions or categories
- a time-window definition (hourly, daily, weekly, monthly or a custom
  window)
- a dynamic definition, whose keys are added while Dagster runs

Each key is one file or folder under `path`. A node reads the dataset as a
dictionary from key to a function that loads that partition, and writes it
as a dictionary from key to data.

In a run with a key, the Kedro IO manager of the dataset reads the partitions
that the key needs and writes the key of the run. A partition mapping, given
under `partition_mapping` on the upstream dataset, says which upstream keys a
downstream key needs. Kedro-Dagster supports `IdentityPartitionMapping`,
`StaticPartitionMapping` and `TimeWindowPartitionMapping`. Between two
time-window definitions with no declared mapping, a key reads the upstream
periods that overlap it, so a weekly node reads the seven days of its week.
A read of a partition that does not exist fails, unless the dataset sets
`allow_missing_partitions: true`. A node that returns other keys than the
run's fails.

In a range run, the IO manager reads the partitions that the range needs and
writes every key of the range. In a
run with no key, it reads every stored partition and writes every key that
the node returns, as `kedro run` does.

In a run with a key or a range, each written key gets its own
materialization, so the asset page shows a status per key. The dataset of a
node that writes every key in a run with no key has an unpartitioned asset,
whose materializations list the keys in their `written_keys` metadata.
[How nodes are grouped by partition key](architecture.md#how-nodes-are-grouped-by-partition-key)
explains which nodes run with a key.

## See also

- [Architecture](architecture.md): how the full Kedro-to-Dagster translation works
- [How to Use Dagster Partitions](../how-to/use-partitions.md): practical guide to partitioned datasets
- [Datasets Reference](../reference/datasets.md): `DagsterPartitionedDataset` and `DagsterNothingDataset` API details
