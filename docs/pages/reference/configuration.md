---
description: "Complete field tables for `dagster.yml`: jobs, executors, schedules, loggers, partition parameters, range runs, and memory storage."
---

# Configuration Reference

Kedro-Dagster expects a standard [Kedro project structure](https://docs.kedro.org/en/stable/get_started/kedro_concepts.html#kedro-project-directory-structure). The main configuration file is `dagster.yml`, located in `conf/<ENV_NAME>/`.

## dagster.yml

Defines jobs, executors, schedules, and loggers for your project, the names of the partition parameters, the maximum number of keys per range run, and where in-memory values are stored between steps.

```yaml
schedules:
  my_job_schedule:
    cron_schedule: "0 0 * * *"

executors:
  my_executor:
    multiprocess:
      max_concurrent: 2

loggers:
  my_logger:
    log_level: INFO
    handlers:
      - class: logging.StreamHandler
        stream: ext://sys.stdout
        formatter: simple
    formatters:
      simple:
        format: "%(asctime)s - %(levelname)s - %(message)s"

jobs:
  my_job:
    pipeline:
      pipeline_name: __default__
      node_namespaces: [my_namespace]
    executor: my_executor
    schedule: my_job_schedule
    loggers: [my_logger]
```

### Jobs

Each job maps a [Kedro pipeline](https://docs.kedro.org/en/stable/build/pipeline_introduction/) to a Dagster job, with optional [filtering](https://docs.kedro.org/en/stable/api/pipeline/kedro.pipeline.Pipeline/#kedro.pipeline.Pipeline.filter). A job can reference a pre-defined executor, schedule, and list of loggers by name.

Accepted pipeline parameters: [`PipelineOptions`](../api/generated/kedro_dagster.config.PipelineOptions.md).

### Job factories

A `jobs:` key that contains `{placeholder}` markers is a **job factory**, the job-level analogue of a [Kedro dataset factory](https://docs.kedro.org/en/stable/catalog-data/kedro_dataset_factories/). Instead of writing one job per namespace by hand, a factory renders one concrete job per **pipeline node namespace**.

The first `node_namespaces` entry is the *binding axis*: it is split on `.`, and each segment is either a `{placeholder}` (bound to that part of a node's namespace) or a literal (which must match). The distinct namespaces of the factory's `pipeline_name` pipeline, at the axis depth, become the jobs:

```yaml
jobs:
  "{product}__data_processing_candidate1":
    pipeline:
      pipeline_name: data_processing
      node_namespaces: ["{product}"] # binding axis: {product} = each namespace
      tags: [candidate1]
    executor: multiprocessing
    schedule: daily
```

If the `data_processing` pipeline has nodes in the namespaces `reviews_predictor` and `price_predictor`, this single key renders two jobs: `reviews_predictor__data_processing_candidate1` and `price_predictor__data_processing_candidate1`, each with the interpolated body.

Key points:

- **Names render forward only.** A concrete name is produced by substituting the binding into the factory key; names are never reverse-parsed. The fixed job-type tail is separated from the placeholder-derived part by `__`, so `{product}__data_processing_candidate1` becomes `reviews_predictor__data_processing_candidate1` (single `_` inside the namespace value, `__` before the tail). Rendered names are valid Dagster names (`[A-Za-z0-9_]`).
- **The whole body is interpolated.** Placeholders are substituted into every string in the job body, not just the key. This includes references such as `executor: "{product}_executor"`.
- **Literal jobs win.** A `jobs:` key without markers is a literal job; on a name collision it takes precedence over a rendered one. When several factories render the same name, the most-specific (most literal characters) supplies the body.

Preview the expansion without launching Dagster:

```bash
kedro dagster list-patterns -e <env>     # the factory ({placeholder}) keys
kedro dagster resolve-patterns -e <env>  # the concrete jobs they render
```

For a step-by-step walkthrough, see [How to Use Job Factories](../how-to/use-job-factories.md).

### Executors

Define how jobs are executed: in-process, multiprocess, Docker, Celery, Kubernetes, etc. Each entry corresponds to a [Dagster executor](https://docs.dagster.io/guides/operate/run-executors#example-executors).

Configuration models per executor type are documented in the [API reference](../api/config.md).

#### Executor key naming

Each executor entry declares exactly one executor type. The key follows one rule:

- Executors provided by **Dagster core** use their short name: `in_process`, `multiprocess`.
- Executors provided by a **`dagster_*` library** use their Dagster symbol name verbatim: `dask_executor`, `docker_executor`, `k8s_job_executor`, `celery_executor`, `celery_docker_executor`, `celery_k8s_job_executor`.

That is why `in_process` sits alongside `docker_executor` rather than `in_process_executor` or `docker`: the suffix tracks where the executor comes from. Library executors additionally require their package to be installed. See the note under each example below.

| Key | Provided by | Requires |
| --- | --- | --- |
| `in_process` | Dagster core | Nothing extra |
| `multiprocess` | Dagster core | Nothing extra |
| `dask_executor` | `dagster_dask` | `pip install dagster-dask` |
| `docker_executor` | `dagster_docker` | `pip install dagster-docker` |
| `k8s_job_executor` | `dagster_k8s` | `pip install dagster-k8s` |
| `celery_executor` | `dagster_celery` | `pip install dagster-celery` |
| `celery_docker_executor` | `dagster_celery_docker` | `pip install dagster-celery-docker` |
| `celery_k8s_job_executor` | `dagster_celery_k8s` | `pip install dagster-celery-k8s` |

!!! warning "Environment variables are not interpolated in `dagster.yml`"

    `${oc.env:MY_VAR}` and `${MY_VAR}` do **not** resolve anywhere in `dagster.yml`,
    and the attempt raises at config load rather than leaving the value
    unsubstituted.

    This is deliberate Kedro behaviour, not a plugin limitation: `OmegaConfigLoader`
    clears the `oc.env` resolver and re-enables it only for the `credentials` config
    key. `credentials.yml` is therefore the one Kedro config file where
    `${oc.env:...}` works.

    To pass secrets to a containerized executor, list bare variable names under
    `env_vars` and read them from `credentials.yml`. See
    [How to Pass Database Credentials](../how-to/pass-credentials.md).

**Multiprocess example** ([`MultiprocessExecutorOptions`](../api/generated/kedro_dagster.config.MultiprocessExecutorOptions.md)):

```yaml
executors:
  my_multiprocess_executor:
    multiprocess:
      max_concurrent: 4
```

**Docker example** ([`DockerExecutorOptions`](../api/generated/kedro_dagster.config.DockerExecutorOptions.md)):

```yaml
executors:
  my_docker_executor:
    docker_executor:
      image: my-custom-image:latest
      registry:
        url: "my_registry.com"
        username: "my_user"
        password: "my_password"
      network: "my_network"
      networks: ["my_network_1", "my_network_2"]
      container_kwargs:
        volumes:
          - "/host/path:/container/path"
        environment:
          - "ENV_VAR=value"
```

!!! note
    The `docker_executor` requires the `dagster-docker` package.

### Schedules

Schedules for jobs, declared under `schedules:` and referenced by name, or inline under a job's `schedule:` key. See the [Dagster scheduling documentation](https://docs.dagster.io/concepts/partitions-schedules-sensors/schedules) and [`ScheduleOptions`](../api/generated/kedro_dagster.config.ScheduleOptions.md).

The fields a schedule takes depend on the partition definition of its job. Loading fails, with a message that names the job and the field, when a schedule sets a field that its job does not take or lacks one that it needs:

| Job | Schedule | `cron_schedule` | `execution_timezone` | Offset fields |
| --- | --- | --- | --- | --- |
| No partition definition | One run at each tick of the cron expression | Required | Allowed | Rejected |
| Time-window definition | One run per period, for the period that just ended | Rejected | Rejected: the time zone of the definition applies | Allowed when the period allows them |
| Static definition | One run per key at each tick of the cron expression | Required | Allowed | Rejected |
| Dynamic definition | None: loading fails | Not applicable | Not applicable | Not applicable |

The offset fields set when the run of each period starts:

| Field | Values | Periods |
| --- | --- | --- |
| `minute_of_hour` | 0 to 59 | Hourly, daily, weekly, monthly |
| `hour_of_day` | 0 to 23 | Daily, weekly, monthly |
| `day_of_week` | 0 (Sunday) to 6 (Saturday) | Weekly |
| `day_of_month` | 1 to 28 | Monthly |

`day_of_month` rejects 29, 30 and 31. The schedule would not tick in the months that lack that day, and each tick requests only the newest complete period, so some periods would never run.

A time-window definition with a custom cron expression, such as one period every six hours, takes no offset field. A schedule rejects unknown fields, so a misspelled field such as `hour_of_dy` fails to load. A named schedule that several jobs share must fit the definition of each of them.

### Loggers

Custom loggers for Dagster runs. See the [logging guide](../how-to/configure-logging.md) for configuration details and [`LoggerCreator`](../api/generated/kedro_dagster.dagster.LoggerCreator.md).

### Partition parameters

The top-level `partition_params` block names the three Kedro parameters that receive the partition key of a run and the bounds of its time window. There is one set of names for the whole project: job runs and asset runs use the same names, and so does the grouping that decides which nodes run per key.

```yaml
partition_params:
  key: run_date              # default: partition_key
  start: window_start        # default: partition_start
  end: window_end            # default: partition_end
```

| Field | Default | Value in a run with a key |
| --- | --- | --- |
| `key` | `partition_key` | The partition key of the run |
| `start` | `partition_start` | The start of the key's time window, in ISO 8601 format. Time-window definitions only. |
| `end` | `partition_end` | The end of the key's time window, in ISO 8601 format. Time-window definitions only. |

A name can be a nested parameter, such as `dates.run_date`. The three names must differ, an empty name is rejected, and an unknown field is rejected. A job entry takes no `partition_params` field.

A Kedro environment can override the block in `conf/<env>/dagster.yml`. The environment's block replaces the base block whole, so a field it does not set takes its default, not the value of the base block.

See [Pass the partition key to a node](../how-to/use-partitions.md#pass-the-partition-key-to-a-node) for what the nodes receive, and [`PartitionParamsOptions`](../api/generated/kedro_dagster.config.PartitionParamsOptions.md).

### Range runs

The top-level `range_runs` block sets the maximum number of keys of a range run for the nodes that carry the Kedro node tag `kedro_dagster.range`. See [Process a range of keys in one run](../how-to/use-partitions.md#process-a-range-of-keys-in-one-run).

```yaml
range_runs:
  max_keys_per_run: 31       # default: 31
  nodes:
    eu.load_sales:
      max_keys_per_run: 90   # default: the project default
```

| Field | Default | Value |
| --- | --- | --- |
| `max_keys_per_run` | 31 | The maximum of every node that carries the tag, unless `nodes` sets one. A positive integer. |
| `nodes` | No entries: every tagged node takes `max_keys_per_run` | The maximum of single nodes, by Kedro node name, with the namespace. Each entry takes one field, `max_keys_per_run`, a positive integer. |

A node's maximum is its value under `nodes`, else `max_keys_per_run`, else 31. An asset whose nodes all carry the tag is backfilled in runs of up to the smallest maximum of its nodes, and a range run of a job is accepted when every node that the run executes carries the tag and the range holds at most the smallest maximum of those nodes.

Loading fails when a value is not a positive integer, when the block or an entry under `nodes` holds an unknown field, such as `max_key_per_run`, or when `nodes` names a node that no registered pipeline holds or that does not carry the tag. A node of a registered pipeline that is not translated can be named.

A Kedro environment can override the block in `conf/<env>/dagster.yml`. The environment's block replaces the base block whole: an environment block that sets only `max_keys_per_run` drops the entries of `nodes`.

See [`RangeRunsOptions`](../api/generated/kedro_dagster.config.RangeRunsOptions.md).

### Memory storage

The top-level `memory_storage` block sets where `kedro_memory_io_manager` stores the value of a `MemoryDataset`, or of a dataset absent from the catalog, between the step that writes it and the steps that read it. See [In-memory values](../explanation/data-flow.md#in-memory-values) for how these values are stored.

```yaml
memory_storage:
  base_path: s3://my-bucket/kedro-dagster/memory  # default: the storage folder of the Dagster instance
  credentials: memory_store                       # default: none
```

| Field | Default | Value |
| --- | --- | --- |
| `base_path` | The storage folder of the Dagster instance | A local folder or an fsspec URL (`s3://`, `gs://`, `abfs://`). Values are stored under `<base_path>/<run id>/<step key>/`. A relative folder is relative to the working directory of each process, as for the paths of the catalog. |
| `credentials` | None: fsspec reads credentials from the environment of the process | The name of an entry of `credentials.yml`, passed to fsspec as storage options. Needs `base_path`. |

The values are stored with `pickle`, and loading a pickle file runs the code it holds. Give write access to the storage under `base_path` to the Dagster deployment only.

An executor whose steps run on other hosts or containers needs a `base_path` that every step can reach: `docker_executor`, `k8s_job_executor`, `celery_executor`, `celery_docker_executor`, `celery_k8s_job_executor`, and `dask_executor` when it connects to a remote scheduler. With the default, each step writes to the storage folder of its own host or container, and a step that reads a value fails with a message that names the dataset, the path it looked up and `memory_storage.base_path`.

`credentials` names an entry of `credentials.yml`, because `dagster.yml` does not resolve environment variables. Kedro-Dagster loads the entry when the project loads and gives it to the IO manager outside its Dagster configuration, so the Dagster UI does not show it. Loading fails when no entry has that name. The entry can hold keys and connection options, read with `${oc.env:...}`:

```yaml
# conf/base/credentials.yml
memory_store:
  key: "${oc.env:MEMORY_STORE_KEY}"
  secret: "${oc.env:MEMORY_STORE_SECRET}"
  client_kwargs:
    endpoint_url: "https://minio.example.com"
```

A container executor must forward these variables with `env_vars`. See [How to Pass Database Credentials](../how-to/pass-credentials.md).

The block rejects unknown fields, so a misspelled field such as `base_pth` fails to load. A Kedro environment can override the block in `conf/<env>/dagster.yml`. The environment's block replaces the base block whole: an environment block that sets only `base_path` uses no `credentials`.

See [`MemoryStorageOptions`](../api/generated/kedro_dagster.config.MemoryStorageOptions.md).

## definitions.py

Auto-generated by the plugin. Serves as the main entry point for Dagster to discover all translated Kedro objects. Contains the Dagster [`Definitions`](https://docs.dagster.io/api/dagster/definitions#dagster.Definitions) object registering all jobs, assets, resources, schedules, and sensors.

The generated file sets the executor and the resources, and leaves out the `io_manager` entry:

- `executor`: the default executor, wrapped with `with_kedro_hooks(executor, dagster_code_location.kedro_runs)`. Asset runs and jobs that have no `executor` in `dagster.yml` use it, and the wrapper fires the Kedro pipeline hooks. Without the wrapper, their node ops fail.
- `resources`: `dagster_code_location.named_resources`, which holds the IO managers of the catalog and `kedro_memory_io_manager`. A `definitions.py` that builds its own resource dictionary must keep these entries.
- No `io_manager` entry. In-memory values go through `kedro_memory_io_manager`, so an `io_manager` resource does not change where they are stored. Set [`memory_storage`](#memory-storage) instead.

In most cases, you should not manually edit `definitions.py`; instead, update your Kedro project or `dagster.yml`. To update a `definitions.py` generated by an earlier release, see [How to Upgrade from 0.8](../how-to/upgrade-from-0-8.md).

## See also

- [CLI Reference](cli.md): command-line interface for the plugin
- [Getting Started](../tutorials/getting-started.md): see the configuration in action
- [How to Configure Custom Executors](../how-to/configure-executors.md): detailed executor YAML examples
- [Data Flow](../explanation/data-flow.md): how values pass between steps
