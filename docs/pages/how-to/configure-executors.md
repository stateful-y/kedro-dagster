# How to Configure Custom Executors

This guide shows you how to configure different execution backends for your Dagster jobs. Use this when you need parallel execution, containerized runs, or distributed computation.

## Prerequisites

- A working Kedro-Dagster project ([Getting Started](../tutorials/getting-started.md))
- Additional packages installed for your chosen executor (noted per section)

## How executor configuration works

Executors are defined in `conf/<env>/dagster.yml` under the `executors` key. Each job references an executor by name. If no executor is specified, the job uses the executor passed to `dg.Definitions` in `definitions.py`.

Kedro pipeline hooks (`before_pipeline_run`, `after_pipeline_run`, `on_pipeline_error`) fire from the executor. Executors defined in `dagster.yml` are wrapped with [`with_kedro_hooks`](../api/generated/kedro_dagster.execution.with_kedro_hooks.md) automatically. If you change the executor passed to `dg.Definitions`, keep it wrapped, with the `KedroRuns` object of the code location:

```python
from kedro_dagster import with_kedro_hooks

defs = dg.Definitions(
    ...,
    executor=with_kedro_hooks(
        dg.multiprocess_executor.configured({"max_concurrent": 4}),
        dagster_code_location.kedro_runs,
    ),
)
```

See [Hook Lifecycle](../explanation/hook-lifecycle.md#pipeline-level-hooks).

<!-- dagster-config-test: skip -->
```yaml
executors:
  my_executor:
    <executor_type>:
      <options>

jobs:
  my_job:
    pipeline:
      pipeline_name: __default__
    executor: my_executor
```

## In-process executor

Runs all steps sequentially in a single process. Useful for debugging and development.

```yaml
executors:
  sequential:
    in_process:
      retries:
        enabled: {}
```

## Multiprocess executor

Runs steps in parallel using separate OS processes on a single machine.

```yaml
executors:
  parallel:
    multiprocess:
      max_concurrent: 4
```

Set `max_concurrent` to the number of CPU cores available or tune based on memory constraints.

## Store in-memory values where every step can reach them

The Docker, Kubernetes and Celery executors below run each step on another host or container, and so does the Dask executor when it connects to a remote scheduler. The value of a `MemoryDataset` then has to be stored where the step that reads it can find it. Before you use one of these executors, set `memory_storage.base_path` in `dagster.yml` to storage that every step can reach:

```yaml
memory_storage:
  base_path: s3://my-bucket/kedro-dagster/memory
  credentials: memory_store  # optional: an entry of credentials.yml
```

Without it, a step that reads an in-memory value fails with a message that names the dataset and `memory_storage.base_path`. See [Memory storage](../reference/configuration.md#memory-storage) for the fields and the `credentials.yml` entry.

## Docker executor

Runs each step in an isolated Docker container. **Requires:** `dagster-docker`.

```bash
pip install dagster-docker
```

```yaml
executors:
  docker:
    docker_executor:
      image: my-project:latest
      network: my_network
      env_vars:
        - KEDRO_ENV=production
        - AWS_DEFAULT_REGION
      container_kwargs:
        volumes:
          - "/data:/data"
```

If you use a private registry:

```yaml
executors:
  docker_private:
    docker_executor:
      image: registry.example.com/my-project:latest
      registry:
        url: registry.example.com
        username: user
        password: pass
```

!!! warning "Do not commit `registry.password`"

    Unlike database credentials, this value cannot currently be sourced from the
    environment: `registry` is typed as a plain string mapping, so neither
    `${oc.env:...}` (not interpolated in `dagster.yml`) nor Dagster's
    `{ env: MY_VAR }` source form validates.

    Keep the populated version of this file out of version control, for example in
    a git-ignored Kedro environment such as `conf/local/`. Alternatively,
    authenticate the Docker daemon out of band with `docker login` and omit the
    `registry` block entirely.

    For database and API secrets, use `env_vars` plus `credentials.yml` instead.
    See [How to Pass Database Credentials](pass-credentials.md).

## Kubernetes executor

Runs each step as a Kubernetes Job. **Requires:** `dagster-k8s`.

```bash
pip install dagster-k8s
```

```yaml
executors:
  k8s:
    k8s_job_executor:
      job_namespace: dagster
      load_incluster_config: true
      max_concurrent: 10
      image_pull_policy: Always
      service_account_name: dagster-worker
      labels:
        team: data-science
      resources:
        requests:
          cpu: "500m"
          memory: "1Gi"
        limits:
          cpu: "2"
          memory: "4Gi"
      step_k8s_config:
        container_config:
          image: my-project:latest
```

If you are running outside the cluster, provide a kubeconfig:

```yaml
executors:
  k8s_external:
    k8s_job_executor:
      load_incluster_config: false
      kubeconfig_file: /path/to/kubeconfig
      job_namespace: dagster
      step_k8s_config:
        container_config:
          image: my-project:latest
```

To override configuration for specific steps:

```yaml
executors:
  k8s_mixed:
    k8s_job_executor:
      job_namespace: dagster
      step_k8s_config:
        container_config:
          image: my-project:latest
      per_step_k8s_config:
        train_model:
          container_config:
            image: my-project-gpu:latest
          pod_spec_config:
            node_selector:
              gpu: "true"
```

## Dask executor

Distributes steps across a Dask cluster. **Requires:** `dagster-dask`.

```bash
pip install dagster-dask
```

Connect to an existing scheduler:

```yaml
executors:
  dask_existing:
    dask_executor:
      cluster:
        existing:
          address: tcp://scheduler:8786
```

Or use a local cluster for development:

```yaml
executors:
  dask_local:
    dask_executor:
      cluster:
        local:
          n_workers: 4
          threads_per_worker: 1
```

## Celery executor

Routes steps through Celery task queues. **Requires:** `dagster-celery`.

```bash
pip install dagster-celery
```

```yaml
executors:
  celery:
    celery_executor:
      broker: redis://redis:6379/0
      backend: redis://redis:6379/1
      include:
        - my_package.definitions
      config_source:
        task_serializer: json
```

## Celery + Docker executor

Combines Celery task routing with Docker container isolation. **Requires:** `dagster-celery-docker`.

```yaml
executors:
  celery_docker:
    celery_docker_executor:
      broker: redis://redis:6379/0
      backend: redis://redis:6379/1
      image: my-project:latest
      network: my_network
```

## Celery + Kubernetes executor

Routes steps through Celery and runs each as a Kubernetes Job. **Requires:** `dagster-celery-k8s`.

```yaml
executors:
  celery_k8s:
    celery_k8s_job_executor:
      broker: redis://redis:6379/0
      backend: redis://redis:6379/1
      job_namespace: dagster
      job_wait_timeout: 86400
      step_k8s_config:
        container_config:
          image: my-project:latest
```

## Assigning executors to jobs

Each job can target a different executor:

```yaml
executors:
  dev:
    in_process: {}
  prod:
    multiprocess:
      max_concurrent: 8

jobs:
  quick_test:
    pipeline:
      pipeline_name: __default__
    executor: dev

  full_run:
    pipeline:
      pipeline_name: __default__
    executor: prod
```

Use environment-specific `dagster.yml` files to switch executors between deployments without changing job definitions:

- `conf/local/dagster.yml`: in-process executor for development
- `conf/production/dagster.yml`: Kubernetes executor for production

## See also

- [Configuration Reference](../reference/configuration.md): complete field tables for all executor options
- [How to Deploy to Production](deploy-to-production.md): end-to-end production deployment
- [Dagster Executor Documentation](https://docs.dagster.io/deployment/executors): official Dagster executor docs
