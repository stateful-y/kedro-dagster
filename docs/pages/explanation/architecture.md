# Architecture

Kedro-Dagster translates a Kedro project into a Dagster code location, mapping pipelines, datasets, nodes, and hooks to their Dagster equivalents. Understanding this architecture helps you reason about how your Kedro project appears and behaves in Dagster.

## How the translation works

When you run `kedro dagster dev`, Kedro-Dagster reads your Kedro project and the configuration under `conf/<ENV>/` to produce a Dagster code location. The selected environment determines which `catalog.yml` and `dagster.yml` are loaded. Translators then:

1. Build one IO manager per catalog dataset, and one asset specification per persisted dataset that no node writes.
2. Map each node to one op, and each set of nodes linked by datasets that are not persisted to one graph-backed asset.
3. Construct jobs by filtering pipelines according to `dagster.yml`.

All generated objects are registered in a single `dagster.Definitions` instance exposed by the generated `definitions.py`.

For a walkthrough with concrete examples, see the [Example Project](../tutorials/example-project.md).

## Concept mapping

The table below summarizes the correspondence between Kedro and Dagster concepts:

| Kedro Concept   | Dagster Concept         | Description |
|-----------------|-------------------------|-------------|
| **Node**        | Op, Asset               | Each [Kedro node](https://docs.kedro.org/en/stable/build/nodes/) becomes one Dagster op, which jobs and assets share. The nodes linked by datasets that are not persisted form one graph-backed asset. |
| **Pipeline**    | Job                     | [Kedro pipelines](https://docs.kedro.org/en/stable/build/pipeline_introduction/) are filtered and translated into Dagster jobs. Jobs can be scheduled and target executors. |
| **Dataset**     | Asset, IO Manager       | Only persisted [Kedro catalog](https://docs.kedro.org/en/stable/catalog-data/introduction/) datasets and `DagsterNothingDataset` markers become Dagster assets. Each catalog dataset has its own IO manager, and in-memory values pass between steps through `kedro_memory_io_manager`. |
| **Hooks**       | Executor, node ops, IO managers | [Kedro hooks](https://docs.kedro.org/en/stable/extend/hooks/introduction/) are executed at the appropriate points in the Dagster job lifecycle. |
| **Parameters**  | Op config               | [Kedro parameters](https://docs.kedro.org/en/stable/configuration/parameters.html) are the config of each op, editable in the launchpad. They are not resources. |
| **Logging**     | Logger                  | [Kedro logging](https://docs.kedro.org/en/stable/develop/logging/) is integrated with Dagster's logging system. |

Additionally, `DagsterPartitionedDataset` gives a Kedro dataset a [Dagster partition definition](https://docs.dagster.io/guides/build/partitions-and-backfills), and `DagsterNothingDataset` declares an order between nodes with no data.

### Catalog translation

Only persisted datasets become Dagster assets. A dataset is persisted when the catalog stores it between runs. Four kinds of datasets are not persisted: an in-memory dataset, a dataset absent from the catalog, a kedro-mlflow `MlflowModelTrackingDataset`, and a kedro-mlflow metric dataset with no `run_id`. Their values exist only in the run that writes them, so they are not assets. A kedro-mlflow tracking dataset that no node of the registered pipelines reads is the exception: it links no nodes, so it is an asset output of its writer, and its writer runs in asset runs.

- **Asset outputs**: each persisted dataset that a node writes is an output of the asset of that node (see [Node translation](#node-translation)).
- **Asset specifications**: each persisted dataset that no translated node writes, such as a raw input, is an asset specification with no parent. Its group is `external`, or the group of its reader when that reader also reads a `DagsterNothingDataset`.
- **Markers**: a `DagsterNothingDataset` is an asset with no data. It orders its writer before its readers. It does not link nodes, so its readers can run in other runs than its writer.
- **IO managers**: each catalog dataset other than a `MemoryDataset` or a `DagsterNothingDataset` has its own IO manager, which wraps its `save` and `load` methods. The value of a `MemoryDataset` or of a dataset absent from the catalog passes between steps through `kedro_memory_io_manager` (see [In-memory values](data-flow.md#in-memory-values)).

A Kedro dataset's `metadata` parameter is propagated to the Dagster asset. For example, `description` appears in the Dagster UI, and `group_name` overrides the default group derived from the node's namespace (see [Asset groups](#asset-groups)).

Each asset also carries a `written_by` metadata entry. It holds one line per declared job that writes the dataset, in the form `<Dagster job name> (node: <node name>)`. It reads `no declared job` when a node of a registered pipeline writes the dataset but no job selects that node, and `outside this project` when no node writes it.

The dataset of a writer of all keys, a node that writes every key of a partitioned dataset in one call (see [How nodes are grouped by partition key](#how-nodes-are-grouped-by-partition-key)), has an unpartitioned asset. Each materialization of that asset lists the keys the node wrote in its `written_keys` metadata. To get a status per key and per-key backfills, give the node the key as an input (`params:partition_key`), which makes it run per key, or let it opt in to [range runs](#range-runs). Its asset is then partitioned.

The asset of a run-scoped output of a set that runs per key (see [Outputs of nodes that run per key](#outputs-of-nodes-that-run-per-key)) carries the partition definition of the set. It shows a status per key, and each key points to the run that wrote the output, although the output is not stored per key.

See [`CatalogTranslator`](../api/generated/kedro_dagster.catalog.CatalogTranslator.md).

### Node translation

Each Kedro node becomes one Dagster op. Every job graph and every asset that holds the node uses this op, so a node runs through the same code in a job run and in an asset run. Node parameters are the config of the op, editable in the Dagster run launchpad.

The nodes linked by a dataset that is not persisted must run in one run, because the value exists only in that run. They form a **linked set** (see [Nodes linked by datasets that are not persisted](#nodes-linked-by-datasets-that-are-not-persisted)). A node linked to no other node is a set of one. Each set that writes a persisted dataset becomes one graph-backed asset definition. It holds one op per node and one output per persisted dataset that its nodes write. Each node runs as its own step, so a failed node can be re-executed alone.

Dagster launches such an asset definition whole. A selection of part of it gives the following results:

| Launch path | Result |
| --- | --- |
| Materialize on the asset page | A dialog lists the other assets of the set. The whole set runs when you confirm. |
| Sensor run request | No run. Each tick of the sensor fails. |
| Asset job (`define_asset_job`) | No run. The job fails when Dagster resolves it. |
| Asset backfill | No run. Dagster 1.13 refuses the backfill at launch. Dagster 1.10 accepts it, and the backfill fails with no run. |

Two sets can depend on each other through persisted datasets although the Kedro pipeline has no cycle. For example, one set holds `train`, which writes `model` and the in-memory `stats`, and `report`, which reads `stats` and `predictions`. The node `predict` is a set of its own: it reads `model` and writes `predictions`. Each set then reads a dataset that the other writes. Dagster refuses a cycle between asset definitions, so such sets share one asset definition. Loading fails when they have different partition definitions, because an asset definition has one.

Each output of an asset has as parents only the inputs of its own node: the persisted datasets that the node reads, directly or through datasets of the set that are not persisted. The asset graph therefore shows the lineage of each dataset, not of the whole set.

An asset run follows the partition rules of a job run (see [How to Use Dagster Partitions](../how-to/use-partitions.md)), and every Kedro hook fires in it: the pipeline hooks from the executor, the node hooks in each op, and the dataset hooks in the IO managers. A selection that holds assets of more than one group, for example keyed assets and assets with no key, cannot run as one run. Launch it as one asset backfill, which Dagster splits into runs in dependency order. When the assets at the root of the selection have different partition definitions, launch one backfill per group.

By default, only the pipelines that a job of `dagster.yml` refers to are translated. `KedroProjectTranslator.to_dagster(translate_all=True)` translates every registered pipeline, so the persisted datasets that nodes selected by no job write can be launched from the asset page. Their `written_by` entry reads `no declared job`. The raw inputs of these pipelines are asset specifications, which cannot be launched.

See [`NodeTranslator`](../api/generated/kedro_dagster.nodes.NodeTranslator.md).

### Pipeline translation

Kedro pipelines become Dagster jobs. Each job is defined from a filtered pipeline and can be scheduled and assigned an executor and loggers via `dagster.yml`.

- **Filtering**: Jobs are defined from Kedro pipelines by filtering nodes, namespaces, tags, and inputs/outputs. See the [configuration reference](../reference/configuration.md#jobs).
- **Scheduling**: Jobs can use cron expressions. See the [schedules section](../reference/configuration.md#schedules).
- **Executors**: Jobs can target different executors. See the [executors section](../reference/configuration.md#executors).
- **Loggers**: Jobs can use custom loggers. See the [logging guide](../how-to/configure-logging.md#configure-dagster-run-loggers).

A job takes the partition definition of the group of its nodes (see [How nodes are grouped by partition key](#how-nodes-are-grouped-by-partition-key)). A job of a key group runs one key per run, or a range of keys when its nodes opt in to range runs and the run carries the range tags (see [Range runs](#range-runs)). A backfill runs its keys in separate runs. A job of the no-key group has no partition definition.

See [`PipelineTranslator`](../api/generated/kedro_dagster.pipelines.PipelineTranslator.md).

### Hook preservation

Every Kedro hook fires in Dagster, in job runs and in asset runs, so hook-based integrations such as kedro-mlflow work without modification:

- **Pipeline hooks** (`after_context_created`, `after_catalog_created`, `before_pipeline_run`, `after_pipeline_run`, `on_pipeline_error`): fired once per run by the executor, when it is wrapped with [`with_kedro_hooks`](../api/generated/kedro_dagster.execution.with_kedro_hooks.md).
- **Node hooks** (`before_node_run`, `after_node_run`, `on_node_error`): fired in each node op.
- **Dataset hooks** (`before_dataset_loaded`, `after_dataset_loaded`, `before_dataset_saved`, `after_dataset_saved`): fired in the `load_input` and `handle_output` methods of the Kedro IO managers.

[Hook Lifecycle](hook-lifecycle.md) explains when each hook fires, the runs that are rejected before the pipeline starts, and the helpers for runs in process.

## Naming conventions

Dagster enforces that asset, op, and job names match `^[A-Za-z0-9_]+$`. Kedro-Dagster applies deterministic transformations so Kedro names map predictably to Dagster names:

- **Datasets**: The dot `.` namespace separator is converted to double underscores `__`. Example: `my.dataset.name` becomes `my__dataset__name`. Internally, double underscores are reversed back to dots.
- **Nodes**: Dots are replaced with double underscores. If the result still contains disallowed characters, the name is replaced with a stable hash placeholder (`unnamed_node_<md5>`).
- **Graphs**: The asset of a linked set is a Dagster graph named after the first node of the set in topological order, then by name, with the suffix `_set`, for example `clean_set`. Each dot of a namespaced node name becomes `__`, so `eu.clean` gives `eu__clean_set`. A graph that has the Dagster name of a node, or of a dataset that no translated node writes, fails to load, with an error that names the graph and the node or the dataset.
- **Run configuration**: In a job run, the parameters of node `clean` are set at `ops.clean.config`. In an asset run, the node sits inside its graph, so the parameters of node `clean` of the graph `clean_set` are set at `ops.clean_set.ops.clean.config`.

These rules are implemented in `src/kedro_dagster/utils.py` by `format_dataset_name`, `format_node_name`, and `unformat_asset_name`.

## Asset groups

Each asset is assigned to a Dagster **group** derived from its Kedro **namespace**:

- **Namespaced nodes** group by their namespace. A node named `marketing.ads.train_model` produces assets in the group `marketing/ads`.
- **Un-namespaced nodes** group by the name of the pipeline they belong to.
- A dataset can override its group with `group_name` in its catalog `metadata`.

Because Kedro pipelines already map to Dagster **jobs**, the pipeline name is *not* folded into the group. The namespace alone defines the group, which keeps groups aligned with your modular-pipeline structure and avoids redundant names like `data_science__data_science`.

Namespaces are hierarchical: on Dagster ≥ 1.13.9 the namespace separator renders as `/`, so `marketing.ads` becomes the nested group `marketing/ads`. These nested groups render as a tree in the asset graph and can be selected with wildcards, e.g. `group:"marketing/*"`. On older Dagster, the namespace falls back to a flat `__`-joined group (`marketing__ads`). A `group_name` override may also use `/`; it degrades to `__` (with a warning) on older Dagster rather than failing. The capability is detected once via `SUPPORTS_HIERARCHICAL_GROUPS` and applied by `_get_node_group_name` / `_normalize_group_name` in `src/kedro_dagster/utils.py`.

!!! warning "Group names changed in this release"
    Namespaced assets previously used a flat `namespace__pipeline` group (e.g. `marketing__ads__data_science`). They now group by namespace alone, rendered hierarchically on Dagster ≥ 1.13.9 (e.g. `marketing/ads`). If you reference a group by its literal string in an asset selection, schedule, or sensor, update it to the new name.

## How nodes are grouped by partition key

A partitioned Dagster job runs one partition key per run, and each node of the job runs once in that run. A node can only take part in such a run if it knows which key to process. Kedro-Dagster therefore sorts every node into a **group**: the key group of one partition definition, whose nodes run once per key, or the no-key group, whose nodes run once with no key. A job holds the nodes of one group, and that group gives the job its partition definition.

A node learns the key in one of two ways: it reads a partitioned dataset, whose partitions are selected from the key, or it declares a partition parameter (`params:partition_key`, `params:partition_start` or `params:partition_end`) as an input, which receives the key. A node that writes a partitioned dataset but learns no key cannot write one key, so it writes every key in one call.

| The node | Group |
| --- | --- |
| Writes a partitioned dataset, and reads one or declares a partition parameter | Key group of the dataset it writes |
| Writes a partitioned dataset, reads none and declares no partition parameter (a writer of all keys) | No key |
| Writes no partitioned dataset, declares a partition parameter and reads a partitioned dataset (a per-key sink) | Key group of the dataset it reads |
| Writes no partitioned dataset and does not both declare a partition parameter and read a partitioned dataset (for example a collector that reads every key) | No key |

A node whose outputs have two partition definitions, or a per-key sink whose inputs have two, is rejected when the project loads.

The grouping is computed over the nodes of every registered Kedro pipeline. The group of a node therefore does not depend on which jobs are declared or which pipelines are translated. See [Use partitions](../how-to/use-partitions.md) for the jobs this grouping leads to.

### Nodes linked by datasets that are not persisted

Some datasets can only be read in the run that wrote them: an in-memory dataset, a dataset that is absent from the catalog, a kedro-mlflow `MlflowModelTrackingDataset`, and a kedro-mlflow metric dataset with no `run_id`. The writer and the readers of such a dataset must run in one run, so they form a **linked set** and share one group. If one node of the set runs per key, every node of the set runs per key. Loading fails when the set holds nodes of two partition definitions, or when it moves a writer of all keys into a key group, because that node cannot know which key to write.

A `DagsterNothingDataset` does not link nodes. It carries no value, so its readers do not need to run in the run of its writer, and each of them is sorted on its own.

### Outputs of nodes that run per key

A backfill runs the keys of a job in separate runs, often at the same time. A node of a key group that writes a persisted dataset that is not partitioned would overwrite that dataset in every run, so loading fails. Three kinds of outputs are allowed:

- partitioned datasets, of which each run writes its own key;
- datasets that are not persisted, and `DagsterNothingDataset` markers;
- **run-scoped** outputs, of which each run writes its own copy: a dataset whose catalog entry sets `metadata.run_scoped: true`, a kedro-mlflow `MlflowModelTrackingDataset`, and a kedro-mlflow metric dataset with no `run_id`. The kedro-mlflow datasets write into the MLflow run of the Dagster run.

### Only exact inputs make a node run per key

A node declares a partition parameter when it takes it as an exact input, such as `params:partition_key`. In a run with a key, the parameter also receives the key inside a parameter group the node takes, such as `params:dates`, and inside the whole `parameters` dictionary. These two forms do not make the node run per key. Most projects have nodes that take `parameters` to read unrelated settings, and that dictionary holds `partition_key` whenever the project defines it. If it made a node run per key, a collector that takes `parameters` would receive one key instead of every key, and a writer of all keys that takes `parameters` would have to return one key.

### Partition parameters that are ordinary parameters

A project may already have a parameter named `partition_key` that has nothing to do with Dagster partitions. When a node declares it and has no partitioned dataset in reach, the node runs with no key, the parameter keeps its Kedro value, and loading logs a warning. When the same node reads a partitioned dataset, the parameter makes it run per key. The `partition_params` setting of `dagster.yml` renames the three partition parameters for the whole project, which removes both effects.

### Range runs

A node that carries the tag `kedro_dagster.range` computes every key of a range in one call. The tag states that the node's code handles any time window. It sits on the node because it is a property of that code, and it stays with the node in every job. The maximum number of keys per run is set in `dagster.yml`, because it depends on the deployment: the memory and the time limit of a run.

Range runs apply to time-window definitions only. The node receives the range as the start of its first period and the end of its last period. A static or dynamic definition has no time window, so it has nothing to pass. A node that declares the key parameter cannot take the tag either: one key has no value for a range of keys.

Dagster sets backfill policies on assets, and an op job has none. An asset whose nodes all carry the tag is backfilled in runs of up to the smallest maximum of its nodes. A job backfill runs one key per run, even when every node of the job carries the tag. A node that belongs to several jobs has one setting, so two jobs cannot give it different policies.

## See also

- [Concepts](concepts.md): the asset-first philosophy and key features behind the translation
- [Configuration Reference](../reference/configuration.md): all `dagster.yml` fields that control job, executor, and schedule creation
- [Getting Started](../tutorials/getting-started.md): hands-on walkthrough of the translation in action
