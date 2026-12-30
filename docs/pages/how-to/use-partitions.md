# How to Use Dagster Partitions

This guide shows you how to split Kedro datasets into Dagster partitions, run your nodes once per partition key, and backfill a range of keys. Use it when your data arrives in slices (days, regions, batches) and you want to process, rerun or backfill one slice at a time.

Every `catalog.yml`, `dagster.yml` and `pipeline_registry.py` shown on this page is a project of the kedro-dagster test suite, under `tests/scenarios/partitions/`. The tests load each project and run its jobs.

## Prerequisites

- A working Kedro-Dagster project ([Getting Started](../tutorials/getting-started.md))
- A dataset that is stored as one file per slice, or that you want to store that way

## Define a partitioned dataset

Declare the dataset with `kedro_dagster.DagsterPartitionedDataset` in `catalog.yml`. The `partition` entry is a Dagster partition definition, and `dataset` is the Kedro dataset that reads and writes one partition:

```yaml title="catalog.yml"
--8<-- "tests/scenarios/partitions/per_key_node/catalog.yml"
```

Each partition key is one file under `path`: the key `2024-01-02` of `raw_sales` is the file `data/01_raw/sales/2024-01-02.csv`. The `partition` entry accepts a `StaticPartitionsDefinition` (a fixed list of keys), a time-window definition (`HourlyPartitionsDefinition`, `DailyPartitionsDefinition`, `WeeklyPartitionsDefinition`, `MonthlyPartitionsDefinition` or `TimeWindowPartitionsDefinition`) or a `DynamicPartitionsDefinition` (keys added while Dagster runs). See [`DagsterPartitionedDataset`](../reference/datasets.md) for every parameter.

A node reads a partitioned dataset as a dictionary from partition key to a function that loads that partition, and writes it as a dictionary from partition key to data:

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/per_key_node/pipeline_registry.py"
```

`kedro run` still works: outside Dagster, the node reads every stored partition and writes every key it returns.

## Declare one job per group of nodes

kedro-dagster puts each node in a group, from the datasets it reads and writes:

- A node that reads and writes partitioned datasets runs **per key**: one run processes one key. Its group is the partition definition of the datasets it writes.
- Any other node runs **with no key**: one run processes everything.
- Nodes linked by a dataset that is not persisted, such as a `MemoryDataset` or a dataset with no catalog entry, are in one group, because they must run in one run.

A job holds the nodes of one group, and takes its partition definition. Declare one job per group in `dagster.yml`. This project has a daily job and a weekly job:

```yaml title="dagster.yml"
--8<-- "tests/scenarios/partitions/daily_and_weekly_jobs/dagster.yml"
```

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/daily_and_weekly_jobs/pipeline_registry.py"
```

```yaml title="catalog.yml"
--8<-- "tests/scenarios/partitions/daily_and_weekly_jobs/catalog.yml"
```

The grouping uses every registered Kedro pipeline, so the group of a node does not depend on which jobs you declare. See [How nodes are grouped by partition key](../explanation/architecture.md#how-nodes-are-grouped-by-partition-key) for the full rules.

### Split one Kedro pipeline into jobs

When one Kedro pipeline holds nodes of several groups, such as a per-key node and a collector, give each group its own job with the filters of the `pipeline` block. Here `to_outputs` keeps the nodes that the partitioned dataset needs, and `from_inputs` keeps the nodes that read it. `from_inputs` keeps only the nodes downstream of the inputs it lists, so list every input that a node of the collector group starts from, not only the partitioned dataset:

```yaml title="dagster.yml"
--8<-- "tests/scenarios/partitions/one_pipeline_two_jobs/dagster.yml"
```

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/one_pipeline_two_jobs/pipeline_registry.py"
```

```yaml title="catalog.yml"
--8<-- "tests/scenarios/partitions/one_pipeline_two_jobs/catalog.yml"
```

Two other ways give the same split:

- List the nodes of each group under `node_names`. Update the lists when you add a node.
- Register one Kedro pipeline per group, and select each one with `pipeline_name`. `kedro run --pipeline` then runs only one group: run both with `kedro run --pipelines <keyed>,<collector>`, and add the new pipeline to a `pipeline_registry.py` that lists its pipelines by name.

The filters of one job combine as in Kedro: different kinds of filter narrow the selection, but `tags` keeps the nodes that have any of the listed tags. A group tag added next to another tag (`tags: [candidate1, keyed]`) does not narrow the job. Use the group tag in place of the other tag, or use `to_outputs`, `from_inputs` or `node_names` next to it. In a [job factory](use-job-factories.md), placeholders are interpolated in these filters too, for example `to_outputs: ["{product}.clean_sales"]`.

## Run one key

In the Dagster UI, open the job's **Launchpad**, pick the partition key, and launch the run. The run processes that key only: each node reads the partitions its key needs and writes the partition of its key.

In Python, use `kedro_dagster.execute_in_process` with `partition_key`:

```python
from kedro_dagster import execute_in_process

from my_project.definitions import dagster_code_location, defs

job = defs.get_job_def("local__clean_sales")
execute_in_process(job, dagster_code_location.kedro_runs, partition_key="2024-01-02")
```

The Dagster name of a job is its name in `dagster.yml` after the Kedro environment and two underscores. The generated `definitions.py` loads the environment `local`, so the job `clean_sales` is `local__clean_sales`. If your `definitions.py` passes another `env` to `KedroProjectTranslator`, use that environment in the examples of this page.

A job whose group has a partition definition needs a key. A run launched without one fails before any node or Kedro hook runs, with a message that names the job and says a partition key is required.

## Run a backfill

A backfill runs one job for several keys. In the Dagster UI, open the job's **Partitions** tab, select **Launch backfill**, and pick the keys or a range. From the command line, with the Dagster daemon running:

```bash
dagster job backfill -f src/my_project/definitions.py -j local__clean_sales --partitions 2024-01-01,2024-01-02,2024-01-03
```

A job backfill launches one run per key. When some runs fail, the backfill page lists them, and you can relaunch the failed keys alone.

## Schedule a partitioned job

A schedule of a job with a time-window definition follows the definition: each tick requests one run, for the period that just ended. Leave out `cron_schedule`, and set the time of the run with the offset fields. This daily job runs at 02:00 for the previous day:

```yaml title="dagster.yml"
--8<-- "tests/scenarios/partitions/daily_schedule/dagster.yml"
```

The time zone of the schedule is the time zone of the definition. This weekly definition is in `Europe/Paris`, and its job runs on Mondays at 06:00, Paris time, for the week that just ended:

```yaml title="catalog.yml"
--8<-- "tests/scenarios/partitions/weekly_schedule/catalog.yml"
```

```yaml title="dagster.yml"
--8<-- "tests/scenarios/partitions/weekly_schedule/dagster.yml"
```

A job with a monthly definition takes `day_of_month`, from 1 to 28. The days 29, 30 and 31 are rejected: the schedule would not tick in the months that lack that day. Each tick requests only the period that just ended, so the skipped periods would never run.

A job with a static definition takes a `cron_schedule`. Each tick requests one run per key:

```yaml title="dagster.yml"
--8<-- "tests/scenarios/partitions/static_schedule/dagster.yml"
```

A job with a dynamic definition cannot be scheduled, because its keys are added while the project runs. The [configuration reference](../reference/configuration.md#schedules) lists which fields each kind of job takes.

## Write the nodes

Each section below is one shape of node, with the project that the tests run. In a run with a key, the node receives the partitions that its key needs, and must return exactly its key.

### Read and write the partition of the run's key

The node of [Define a partitioned dataset](#define-a-partitioned-dataset) receives one entry, the key of the run, and returns one entry with the same key. Two such nodes in a chain run in one run per key:

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/chain_of_per_key_nodes/pipeline_registry.py"
```

### Read two partitioned datasets

A node that reads two datasets of the same definition receives the key of the run from each:

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/two_partitioned_inputs/pipeline_registry.py"
```

### Read a whole dataset next to a partition

A dataset that is not partitioned is read whole, in every run:

```yaml title="catalog.yml"
--8<-- "tests/scenarios/partitions/extra_unpartitioned_input/catalog.yml"
```

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/extra_unpartitioned_input/pipeline_registry.py"
```

### Write two partitioned datasets

A node can write several partitioned datasets when they have one partition definition. It returns one dictionary per output, each with the key of the run:

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/two_outputs_one_definition/pipeline_registry.py"
```

### Read static keys that have other names

When the input and the output have different static keys, declare a `partition_mapping` on the input dataset. It is keyed by the name of the dataset that the reading node writes:

```yaml title="catalog.yml"
--8<-- "tests/scenarios/partitions/renamed_static_keys/catalog.yml"
```

In the run of the key `eu`, the node receives `region_eu` and returns `eu`:

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/renamed_static_keys/pipeline_registry.py"
```

Two different static definitions with no mapping fail at load time, because no default mapping applies.

### Read the days of a week

A weekly node that reads a daily dataset receives the seven days of its week. No mapping is needed between two time-window definitions: the default reads the periods that overlap the key of the run.

```yaml title="catalog.yml"
--8<-- "tests/scenarios/partitions/weekly_reads_daily/catalog.yml"
```

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/weekly_reads_daily/pipeline_registry.py"
```

A run fails when one of the seven days is missing. Set `allow_missing_partitions: true` on the input dataset to receive the days that exist instead.

### Read the previous day

A `TimeWindowPartitionMapping` with offsets shifts the keys that a node reads. Here `compute_revenue` reads the sales of its day and the prices of the day before:

```yaml title="catalog.yml"
--8<-- "tests/scenarios/partitions/shifted_input/catalog.yml"
```

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/shifted_input/pipeline_registry.py"
```

For the first day of the definition, the previous day does not exist, and `prices` is an empty dictionary.

### Pass a value in memory to the next node

An output with no catalog entry stays in memory. Its reader is linked to its writer, so both run in the same run, with the same key:

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/in_memory_output/pipeline_registry.py"
```

### Write every key from a job with no key

A node that reads no partitioned dataset and writes one runs with no key. It writes every key it returns, so one run fills the dataset. Each key must be a key of a static or time-window definition: a daily definition holds the key of a day once the day has ended. A dynamic definition accepts any key and registers the new ones. The asset of the dataset has no partitions: each run records one materialization with no key, and its `written_keys` metadata lists the keys the node wrote.

```yaml title="catalog.yml"
--8<-- "tests/scenarios/partitions/writer_of_all_keys/catalog.yml"
```

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/writer_of_all_keys/pipeline_registry.py"
```

### Read every key from a job with no key

A **collector** reads a partitioned dataset, writes no partitioned dataset and declares no partition parameter (`params:partition_key`, `params:partition_start` or `params:partition_end`). It runs with no key and receives every stored partition:

```yaml title="catalog.yml"
--8<-- "tests/scenarios/partitions/collector/catalog.yml"
```

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/collector/pipeline_registry.py"
```

A collector job is an ordinary job with no partition definition. Launch it after the keyed runs it summarizes have succeeded. Do not give the keyed job and the collector job the same `schedule`: both then start at the same tick, and the collector reads the partitions of the previous tick, or none. Schedule the keyed job only, and launch the collector from a Dagster sensor that requests a run once the latest run of every key has succeeded and was created after the latest collector run. Read the latest run of each key in any status: a newer run in progress or failed must hide an older success, or the collector can run while new keyed runs still write. The [example project](../tutorials/example-project.md#order-the-jobs-with-a-schedule-and-sensors) has such a sensor.

Dagster creates a sensor stopped, as it does a schedule: start it once after the deploy, or set `default_status=dg.DefaultSensorStatus.RUNNING` on it. A job that runs after the collector, such as a training job, follows the same rule: launch it from a sensor on the success of the collector run, not from the schedule of the keyed job.

## Pass the partition key to a node

A node that needs the key itself, for example to query a source for one day, declares the partition parameter `params:partition_key` as an input. In a run with a key, the node receives the run's key in place of the value in `parameters.yml`. A node that writes a partitioned dataset and declares the parameter runs per key, even when it reads no partitioned dataset:

```yaml title="parameters.yml"
--8<-- "tests/scenarios/partitions/producer_of_one_key/parameters.yml"
```

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/producer_of_one_key/pipeline_registry.py"
```

The parameter must exist in `parameters.yml`: it is the value the node receives with `kedro run`. To run the same node for one key with Kedro, pass the key on the command line:

```bash
kedro run --params="partition_key=2024-01-02"
```

A node that writes no partitioned dataset runs per key when it declares a partition parameter and reads a partitioned dataset. It reads the partition of the run's key:

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/per_key_sink/pipeline_registry.py"
```

### Receive the bounds of a time window

With a time-window definition, such as a daily definition, the parameters `params:partition_start` and `params:partition_end` receive the start and the end of the key's window in ISO 8601 format: `2024-01-02T00:00:00+00:00` and `2024-01-03T00:00:00+00:00` for the key `2024-01-02`. A static or dynamic definition has no window, so a node of such a job that declares either parameter fails to load.

### Receive the key inside a group of parameters

A node that takes a parameter group, such as `params:dates`, or the whole `parameters` dictionary, receives the key in the entry of the partition parameter, when the group has that entry. No entry is added to a group that lacks it. Taking the group does not make the node run per key: only an exact input such as `params:partition_key` does. [Only exact inputs make a node run per key](../explanation/architecture.md#only-exact-inputs-make-a-node-run-per-key) explains why.

### Rename the partition parameters

If your pipelines already receive the key under another name, set the names once for the project with `partition_params` in `dagster.yml`:

```yaml title="dagster.yml"
--8<-- "tests/scenarios/partitions/renamed_key_producer/dagster.yml"
```

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/renamed_key_producer/pipeline_registry.py"
```

The [configuration reference](../reference/configuration.md#partition-parameters) lists the three names and their defaults.

### Run with no key

In a run with no key, the partition parameters keep their values from `parameters.yml`, including `null`. A node that declares a partition parameter but reads and writes no partitioned dataset, and is not linked to a node that runs per key, always runs with no key. Loading succeeds and logs a warning that names the node. If the parameter is an ordinary parameter of your project, rename the project's partition parameters with `partition_params` to remove the warning.

## Process a range of keys in one run

A node that runs per key computes one key per run. When its code can compute any time window, for example with one query over 30 days, tag the node `kedro_dagster.range`. A run that covers a range of keys then calls the node once for the whole range:

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/range_runs/pipeline_registry.py:load"
```

In a range run, the node receives:

- for each partitioned input, the partitions that every key of the range needs, in one dictionary;
- in `params:partition_start` and `params:partition_end`, the start of the first period and the end of the last period of the range: `2024-03-01T00:00:00+00:00` and `2024-03-11T00:00:00+00:00` for the range `2024-03-01` to `2024-03-10`;
- in a parameter group such as `params:dates`, or in `parameters`, the same window in the start and end entries. The key entry keeps its value from `parameters.yml`, because a range has no single key.

It must return exactly the keys of the range for each partitioned output. A dictionary with a key missing, or with a key outside the range, fails the run before that dataset is written. A run-scoped output, such as `load_report` above, which the catalog flags with `metadata.run_scoped: true` (see [Outputs that belong to the run](#outputs-that-belong-to-the-run)), is written once for the range. With `kedro run`, the tag does nothing.

A range run holds at most 31 keys by default. Set another maximum for the project, or for one node, with `range_runs` in `dagster.yml`:

```yaml title="dagster.yml"
--8<-- "tests/scenarios/partitions/range_runs/dagster.yml:range_runs"
```

A node's maximum is its value under `nodes`, else `max_keys_per_run`, else 31. Name a namespaced node by its full Kedro name, such as `eu.load_sales`. The [configuration reference](../reference/configuration.md#range-runs) lists the fields.

A run holds at most the smallest maximum of its nodes. In this example, `measure` and `score` are linked by the in-memory dataset `sales_stats`, so they always run in one run. That run holds at most 10 keys, the maximum of `score`, although `measure` allows 20:

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/range_runs/pipeline_registry.py:scoring"
```

These nodes cannot take the tag, and loading fails with an error that names the node:

- a node of a static or dynamic definition, or a node that runs with no key, because it has no time window to receive;
- a node that declares `params:partition_key`, because a range has no single key to pass. Read the window from `params:partition_start` and `params:partition_end` instead.

[Range runs](../explanation/architecture.md#range-runs) explains these rules.

How the keys of a range are launched:

- **Asset backfill.** Backfill the assets of the nodes. When every node of an asset carries the tag, the backfill runs up to the smallest maximum of these nodes in each run. Otherwise it runs one key per run.
- **Job backfill.** A job backfill runs one key per run, even when every node of the job carries the tag.
- **Job run with the range tags.** A run with the tags `dagster/asset_partition_range_start` and `dagster/asset_partition_range_end` covers the range between them:

```python
from kedro_dagster import execute_in_process

from my_project.definitions import dagster_code_location, defs

job = defs.get_job_def("local__load_sales")
tags = {"dagster/asset_partition_range_start": "2024-03-01", "dagster/asset_partition_range_end": "2024-03-10"}
execute_in_process(job, dagster_code_location.kedro_runs, tags=tags)
```

A range run fails before any node or Kedro hook runs when:

- the nodes of the run run with no key, or per key of a definition that is not a time-window definition;
- a range tag is not a key of the definition, or the start comes after the end;
- a node that the run executes does not carry the tag;
- the range holds more keys than the smallest maximum of the nodes that the run executes.

The message names each cause that applies. A run that executes part of a job, such as a re-execution of some of its steps, is checked against the nodes it executes.

## Which datasets can be backfilled

| Node shape | Job | How its keys are written |
|------------|-----|--------------------------|
| Reads and writes partitioned datasets | Job of the definition it writes | One key per run, by a backfill |
| Linked to such a node by an in-memory dataset | Same job as that node | One key per run, by a backfill |
| Reads no partitioned dataset, writes one | Job with no key | All keys at once, by one run |
| Reads a partitioned dataset, writes none, declares no partition parameter | Job with no key | No partitioned output |
| Reads a partitioned dataset, writes none, declares a partition parameter (key, start or end) | Job of the definition it reads | No partitioned output |

- A job backfill runs one key per run. An asset backfill of nodes that carry the tag `kedro_dagster.range` runs several keys per run: see [Process a range of keys in one run](#process-a-range-of-keys-in-one-run).
- A dataset that no declared job writes can still be launched from its asset page. The asset page names the job that writes the dataset, if one does.
- Each run of a backfill loads the Kedro project and creates its own Kedro session, so the runs have different session ids. A versioned dataset that is not partitioned gets one save version per run. Partition files do not collide, because each run writes its own key.
- The runs of a backfill share the backfill id, in the run tag `dagster/backfill`. Pipeline hooks receive it as `dagster_backfill_id` (see [Pipeline hook run_params](../reference/hooks.md#pipeline-hook-run_params)).
- A backfill of a daily asset and a weekly asset that reads it, over less than a week, also launches the weekly run of that week. That run fails on the days that are missing.

## Outputs that belong to the run

A node that runs per key cannot write a persisted dataset that is not partitioned: each run of a backfill would overwrite it, so loading fails. When the output does not collide between runs, mark it with `metadata.run_scoped: true`:

```yaml title="catalog.yml"
--8<-- "tests/scenarios/partitions/run_scoped_output/catalog.yml"
```

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/run_scoped_output/pipeline_registry.py"
```

The flag is a promise that each run writes its own copy, for example under a path or a table that includes the run. kedro-dagster does not check it. The kedro-mlflow datasets `MlflowModelTrackingDataset` and the metric datasets with no `run_id` are run-scoped without the flag: they write into the MLflow run of the Dagster run.

## Read and write partitions in a hand-written asset

A `@dg.asset` that you write in `definitions.py` can read or write a `DagsterPartitionedDataset` of the project. The data has the same form as for a node: a dictionary from partition key to a load function for an input, and from partition key to data for an output. Dagster selects the keys from the partition definition of your asset, except in the cases listed below:

```python
import dagster as dg

daily = dg.DailyPartitionsDefinition(start_date="2024-01-01")


@dg.asset(
    partitions_def=daily,
    ins={"clean_sales": dg.AssetIn(key=["local", "clean_sales"])},
)
def sales_count(context, clean_sales):
    context.add_output_metadata({key: len(load()) for key, load in clean_sales.items()})
```

Add the asset to the `assets` of `dg.Definitions`. In the run of the key `2024-01-02`, `clean_sales` holds that key only. The checks are those of a node:

- A read fails when a partition is missing, unless the catalog entry sets `allow_missing_partitions: true`.
- To read other keys, set `partition_mapping` on the `AssetIn`. The `partition_mapping` of the catalog entry applies to Kedro nodes only.
- An asset that writes the dataset sets `io_manager_key="local__clean_sales_io_manager"` and must return exactly the key of its run. It needs an asset key of its own, such as `["local", "sales_summary"]`: the key of the dataset, `["local", "clean_sales"]`, is already the key of a kedro-dagster asset, so `dg.Definitions` fails with `Duplicate asset key`. Dagster then shows no dependency between your asset and the nodes that read the dataset.
- Every written key must be a key of the static or time-window definition of the dataset, whatever the definition of your asset. Otherwise the write fails and writes nothing.
- An asset with no partition definition reads every stored partition, and writes every key it returns, under the rule above. An op that belongs to no asset also reads every stored partition, in a run with a key too.
- When a node that runs with no key, a writer of all keys, writes the dataset, the asset of the dataset has no partitions. Dagster then selects no key, so your asset reads every stored partition, also in a run with a key, and no partition is reported as missing. Pick the entry of `context.partition_key` in the asset.

## Use a dynamic partition definition

A `DynamicPartitionsDefinition` has no keys until they are added. Declare it with a `name`; datasets with the same name share the keys:

```yaml title="catalog.yml"
--8<-- "tests/scenarios/partitions/dynamic_batches/catalog.yml"
```

```yaml title="dagster.yml"
--8<-- "tests/scenarios/partitions/dynamic_batches/dagster.yml"
```

```python title="pipeline_registry.py"
--8<-- "tests/scenarios/partitions/dynamic_batches/pipeline_registry.py"
```

Add keys in one of three ways:

- Run a writer of all keys in a job with no key, such as `split_batches` above. kedro-dagster registers the keys it writes.
- Add them by hand on the asset page of the dataset in the Dagster UI.
- Call `instance.add_dynamic_partitions("batches", ["b3"])` on the Dagster instance.

A keyed run needs a registered key: Dagster does not launch a run for a key that is not registered.

## Understand the load-time errors

kedro-dagster checks the groups and the mappings when it loads the project, before Dagster sees any job. Each error starts with what it is about, most often a node or a job:

| Message starts with | Meaning | Fix |
|---------------------|---------|-----|
| `Job '...' cannot run with one partition key` | The job holds nodes of several groups. The message lists each group with its nodes. | Split the job, for example with `to_outputs` and `from_inputs`. See [Split one Kedro pipeline into jobs](#split-one-kedro-pipeline-into-jobs). |
| `Job '...' holds '...' but not '...'` | The job holds part of the nodes linked by an in-memory dataset. | Add the missing nodes to the job, or persist the dataset that links them. |
| `Node '...' writes datasets with different partition definitions` | A node writes two definitions. | Split the node. |
| `Node '...' declares '...' and reads datasets with different partition definitions` | A node that declares a partition parameter and writes no partitioned dataset reads two definitions. | Split the node, or remove the partition parameter so that the node runs once with no key. |
| `Nodes linked by datasets that are not persisted` | Nodes that must run in one run have different definitions. | Persist the linking datasets, or give the nodes one definition. |
| `Node '...' is linked to nodes that run per key` | A linked node writes partitions but has no partitioned input to take its key from. | Persist the linking dataset, or give the node a partitioned input. |
| `Node '...' runs per key (...) and writes '...', which is persisted and not partitioned` | Each run of a backfill would overwrite the output. | Partition the output, write it from a job with no key, or see [Outputs that belong to the run](#outputs-that-belong-to-the-run). |
| `Node '...' runs per key of ...` | No default mapping applies to a read of the node, or the declared mapping does not fit the two definitions. The message names the dataset it reads. | Declare a `partition_mapping` that fits, as the message says. |
| `The assets of these sets of nodes depend on each other through` | Linked nodes and the nodes they read from are built as one asset, and they have different definitions. | Give these nodes one definition, or persist the dataset that links the nodes of one set. |
| `Nodes '...' and '...' are built into one asset` | Two nodes of one asset read one dataset with different mappings. | Declare one mapping, or persist the dataset that links the nodes. |
| `Node '...' declares 'params:...', a partition parameter, but` | The parameter is not in the Kedro parameters. | Add it to `parameters.yml`. |
| `Node '...' declares 'params:...' and runs per key of` | The node declares the start or end parameter in a job whose definition has no time window. | Remove the parameter from the node's inputs, or use a time-window definition. |
| `The asset of the nodes linked to '...' is a Dagster graph named` | The name of the asset of linked nodes is also the name of a node, or of a dataset that no translated node writes. The message names it. | Rename the node or the dataset that the message names. |
| `Node '...' carries the tag 'kedro_dagster.range'` | The node runs with no key, its definition has no time window, or it declares the key parameter. | Remove the tag, or read the window from the start and end parameters. |
| `` `range_runs.nodes` names the node '...' `` | No registered pipeline holds the node, or the node does not carry the tag. | Use the full Kedro node name, add the tag, or remove the entry. |

Loading also fails when a node of a translated pipeline uses a catalog entry that cannot be built, for example an entry with a misspelled argument. The error is the one of the entry, and it names the dataset: see [A catalog entry cannot be built](troubleshoot.md#a-catalog-entry-cannot-be-built).

A node that declares a partition parameter but cannot run per key logs a warning, not an error: see [Run with no key](#run-with-no-key).

## See also

- [`DagsterPartitionedDataset`](../reference/datasets.md): every parameter of the dataset
- [How nodes are grouped by partition key](../explanation/architecture.md#how-nodes-are-grouped-by-partition-key): the grouping rules
- [Configuration Reference](../reference/configuration.md): job and pipeline filter options in `dagster.yml`
- [Dagster partitions](https://docs.dagster.io/guides/build/partitions-and-backfills): partition definitions and mappings in Dagster
