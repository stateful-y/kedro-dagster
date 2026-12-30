# Example Project

In this tutorial, we will explore an advanced Kedro project deployed with Dagster. We will clone the [kedro-dagster-example](https://github.com/stateful-y/kedro-dagster-example) repository, run it locally, and observe how dynamic pipelines, partitions, MLflow, and Optuna are translated into Dagster objects.

You can preview the project's pipelines on the [shared Kedro-Viz page](https://stateful-y.github.io/kedro-dagster-example/).

## Project overview

The example builds on the [Kedro Spaceflights tutorial](https://docs.kedro.org/en/stable/tutorial/spaceflights_tutorial.html) with additions inspired by the [GetInData blog post on dynamic pipelines](https://getindata.com/blog/kedro-dynamic-pipelines/) and modified to demonstrate [Dagster partitions](https://docs.dagster.io/guides/build/partitions-and-backfills). Key features:

- **Multi-environment support**: `local`, `dev`, `staging`, and `prod` environments, each with its own `dagster.yml` and `catalog.yml` under `conf/<ENV>/`.
- **Partitioned jobs**: the companies data is preprocessed one partition key per run, and Dagster sensors launch the next jobs.
- **MLflow integration**: Experiment tracking and model registry via [kedro-mlflow](https://github.com/Galileo-Galilei/kedro-mlflow).
- **Hyperparameter tuning with Optuna**: Distributed optimization via the [`optuna.StudyDataset`](https://docs.kedro.org/projects/kedro-datasets/en/kedro-datasets-9.0.0/api/kedro_datasets_experimental/optuna.StudyDataset/).

## Quick start

We begin by cloning the repository and running it locally.

1. **Clone the repository** at the tag that matches this release of Kedro-Dagster:

    ```bash
    git clone --branch kedro-dagster-1.0 https://github.com/stateful-y/kedro-dagster-example.git
    cd kedro-dagster-example
    ```

2. **Install dependencies** (using [uv](https://github.com/astral-sh/uv)):

    ```bash
    uv sync
    source .venv/bin/activate
    ```

3. **Allow the logging classes of Kedro-Dagster**. The project's `conf/logging.yml` uses them, and Kedro only imports logging classes from allowlisted modules. Without this, the next commands fail with `Logging reference 'kedro_dagster.logging.DagsterColoredFormatter' is not permitted`:

    ```bash
    export KEDRO_LOGGING_MODULE_ALLOWLIST=kedro_dagster
    ```

4. **Run Kedro pipelines** as usual. With `KEDRO_ENV` unset, the project uses the `local` environment:

    ```bash
    uv run kedro run
    ```

5. **List Dagster definitions** to see what the plugin generates:

    ```bash
    uv run kedro dagster list defs --env local
    ```

    In `local`, it lists four jobs, no schedule and two sensors. Notice that this repository is already initialized for Kedro-Dagster, so you do not need to run `kedro dagster init`.

6. **Launch the Dagster UI**:

    ```bash
    uv run kedro dagster dev --env local
    ```

    Our persisted Kedro datasets appear as Dagster assets and our pipelines as Dagster jobs:

    <figure markdown>
    ![Lineage graph of assets](../../assets/example/local_asset_graph_dark.png#only-dark){data-gallery="assets-dark"}
    ![Lineage graph of assets](../../assets/example/local_asset_graph_light.png#only-light){data-gallery="assets-light"}
    <figcaption>Dagster Asset Lineage Graph generated from the example Kedro project.</figcaption>
    </figure>

    <figure markdown>
    ![List of assets](../../assets/example/local_asset_list_dark.png#only-dark){data-gallery="assets-dark"}
    ![List of assets](../../assets/example/local_asset_list_light.png#only-light){data-gallery="assets-light"}
    <figcaption>Dagster Asset List generated from the example Kedro project.</figcaption>
    </figure>

    In-memory datasets are not assets. Only the nodes that a job selects are translated, so `local` shows the assets of the `price_predictor` pipelines of the variant `test1`.

## Dynamic pipelines

This example builds pipelines dynamically and separates them across environments using the `KEDRO_ENV` environment variable. The selected environment controls which configuration files are loaded from `conf/<ENV>/` and, as a result, which jobs appear in the Dagster UI.

Commands select the environment in two ways:

- `kedro dagster dev` and `kedro dagster list defs` read `--env` (short form `-e`), and set `KEDRO_ENV` from it, for example `uv run kedro dagster dev --env staging`.
- Plain Kedro commands read `KEDRO_ENV`, because the settings and the pipeline registry select the products, variants and pipelines from it. `kedro run --env staging` alone loads the `staging` configuration with the `local` pipelines, so set the variable instead: `KEDRO_ENV=staging uv run kedro run`.

The `dev` environment also needs the Postgres variables of [Optuna hyperparameter tuning](#optuna-hyperparameter-tuning) before its definitions load.

Pipelines are parameterized by namespace and tags. Rather than a custom `merge` resolver, parameters are namespaced via YAML inheritance.

The split across environments is orchestrated in [`settings.py`](https://github.com/stateful-y/kedro-dagster-example/blob/kedro-dagster-1.0/src/kedro_dagster_example/settings.py):

```python
if KEDRO_ENV == "local":
    DYNAMIC_PIPELINES_MAPPING = {
        "reviews_predictor": ["base", "candidate1"],
        "price_predictor": [
            "base",
            "candidate1",
            "test1",
        ],
    }
elif KEDRO_ENV == "dev":
    DYNAMIC_PIPELINES_MAPPING = {
        "price_predictor": ["test1"],
    }
elif KEDRO_ENV == "staging":
    DYNAMIC_PIPELINES_MAPPING = {
        "reviews_predictor": ["candidate1"],
        "price_predictor": ["candidate1"],
    }
elif KEDRO_ENV == "prod":
    DYNAMIC_PIPELINES_MAPPING = {
        "reviews_predictor": ["base"],
        "price_predictor": ["base"],
    }
else:
    raise ValueError(f"Unknown KEDRO_ENV value: {KEDRO_ENV}")
```

And [`pipeline_registry.py`](https://github.com/stateful-y/kedro-dagster-example/blob/kedro-dagster-1.0/src/kedro_dagster_example/pipeline_registry.py) registers only the pipelines relevant to the active environment:

```python
KEDRO_ENV = os.getenv("KEDRO_ENV", "local")


def register_pipelines() -> dict[str, Pipeline]:
    pipelines = find_pipelines()

    env_pipeline_names = ["companies_partitions", "data_processing", "data_science"]
    if KEDRO_ENV in ["local", "dev"]:
        env_pipeline_names.append("model_tuning")

    # Kedro >= 1.7 only discovers the pipelines requested by the run, so skip the absent ones
    pipelines = {name: pipelines[name] for name in env_pipeline_names if name in pipelines}

    pipelines["__default__"] = sum(pipelines.values(), start=Pipeline([]))
    return pipelines
```

Notice that the `DYNAMIC_PIPELINES_MAPPING` is used to build pipeline variants dynamically inside each pipeline definition function. Changing `KEDRO_ENV` switches both configuration and the set of dynamic pipelines, which changes the jobs that appear in the UI.

## Environments at a glance

The example defines four environments under `conf/<ENV>/`, each with its own `catalog.yml` and `dagster.yml`:

- **`local`**: Development on one machine, with SQLite for Optuna.
- **`dev`**: Like `local`, with the `model_tuning` pipeline on a Postgres database (see [Optuna hyperparameter tuning](#optuna-hyperparameter-tuning)).
- **`staging`** and **`prod`**: Production-style configuration, with three jobs per product and a daily schedule.

Each job names its executor in `dagster.yml`: `multiprocessing` runs each step in its own process, and `sequential` runs every step in one process. The `data_science` jobs use `sequential` in every environment, for the reason given in [MLflow integration](#mlflow-integration).

Here is `conf/staging/dagster.yml`, which shows how loggers, executors, schedules, and jobs fit together. The `jobs` block uses **job factories**: keys with a `{product}` placeholder that expand into one job per pipeline namespace:

```yaml
loggers:
  file_logger:
    log_level: INFO
    formatters:
      simple:
        format: "[%(asctime)s] %(levelname)s - %(message)s"
    handlers:
      - class: logging.handlers.RotatingFileHandler
        level: INFO
        formatter: simple
        filename: dagster_run_info.log
        maxBytes: 10485760 # 10MB
        backupCount: 20
        encoding: utf8
        delay: True

  console_logger:
    log_level: INFO
    formatters:
      simple:
        format: "[%(asctime)s] %(levelname)s - %(message)s"
    handlers:
      - class: logging.StreamHandler
        stream: ext://sys.stdout
        formatter: simple

executors:
  sequential:
    in_process:

  multiprocessing:
    multiprocess:
      max_concurrent: 2

schedules:
  daily:
    cron_schedule: "30 2 * * *"

jobs:
  # Factories: '{product}' renders one job per product namespace.
  # The sensors pair jobs whose keys differ only in `companies_partitions`.

  # One run per partition key. The daily schedule launches all three.
  "{product}__companies_partitions_candidate1":
    pipeline:
      pipeline_name: companies_partitions
      node_namespaces:
      - "{product}"
      tags:
      - candidate1
    loggers: ["file_logger", "console_logger"]
    executor: multiprocessing
    schedule: daily

  # No key. The collect_ sensor launches it once every key has succeeded.
  "{product}__data_processing_candidate1":
    pipeline:
      pipeline_name: data_processing
      node_namespaces:
      - "{product}"
      tags:
      - candidate1
    loggers: ["file_logger", "console_logger"]
    executor: multiprocessing

  # No key. The train_ sensor launches it after data_processing succeeds.
  "{product}__data_science_candidate1":
    pipeline:
      pipeline_name: data_science
      node_namespaces:
      - "{product}"
      tags:
      - candidate1
    loggers: ["file_logger", "console_logger"]
    executor: sequential
```

Each Dagster job is generated from a filtered Kedro pipeline (selected by `pipeline_name` and narrowed by `node_namespaces` or `tags`; see [`PipelineOptions`](../api/generated/kedro_dagster.config.PipelineOptions.md)). Here the three `{product}` **job factories** render six jobs, named `staging__<product>__companies_partitions_candidate1`, `staging__<product>__data_processing_candidate1` and `staging__<product>__data_science_candidate1` for each of `price_predictor` and `reviews_predictor`. Preview what the factories expand to with `KEDRO_ENV=staging uv run kedro dagster resolve-patterns -e staging`: the command reads `dagster.yml` from `-e` and the pipelines from `KEDRO_ENV`. See [How to Use Job Factories](../how-to/use-job-factories.md). The `prod` environment goes further, interpolating `{product}` into a per-product `executor` reference for the keyed and `data_processing` jobs.

The jobs, schedules and sensors of each environment are:

| Environment | Jobs | Schedules | Sensors |
| --- | --- | --- | --- |
| `local` | `local__price_predictor_companies_partitions_test1`, `local__price_predictor_data_processing_test1`, `local__price_predictor_data_science_test1`, `local__price_predictor_model_tuning_test1` | none | `collect_local__price_predictor_data_processing_test1`, `train_local__price_predictor_data_science_test1` (stopped by default) |
| `dev` | `dev__price_predictor_companies_partitions_test1`, `dev__price_predictor_data_processing_test1`, `dev__price_predictor_data_science_test1`, `dev__price_predictor_model_tuning_test1` | none | `collect_dev__price_predictor_data_processing_test1`, `train_dev__price_predictor_data_science_test1` (stopped by default) |
| `staging` | `staging__<product>__companies_partitions_candidate1`, `staging__<product>__data_processing_candidate1`, `staging__<product>__data_science_candidate1` | `<product>__companies_partitions_candidate1_daily_schedule` | `collect_staging__<product>__data_processing_candidate1`, `train_staging__<product>__data_science_candidate1` |
| `prod` | `prod__<product>__companies_partitions_base`, `prod__<product>__data_processing_base`, `prod__<product>__data_science_base` | `<product>__companies_partitions_base_daily_schedule` | `collect_prod__<product>__data_processing_base`, `train_prod__<product>__data_science_base` |

In `staging` and `prod`, `<product>` is `price_predictor` and `reviews_predictor`.

## Partitions in practice

Every environment uses Dagster partitions via `DagsterPartitionedDataset`. The companies data is stored as three CSV files, a static partition definition in `conf/base/catalog.yml`:

```yaml
companies_dagster_partition:
  type: kedro_dagster.DagsterPartitionedDataset
  path: data/01_raw/companies/
  dataset:
    type: pandas.CSVDataset
  partition:
    type: dagster.StaticPartitionsDefinition
    partition_keys: ["1.csv","2.csv", "3.csv"]
  partition_mapping:
    "{namespace}.preprocessed_companies_dagster_partition":
      type: dagster.StaticPartitionMapping
      downstream_partition_keys_by_upstream_partition_key:
        1.csv: 10.csv
        2.csv: 20.csv
        3.csv: 30.csv
  metadata:
      description: "Dagster partition of raw CSV file containing companies' data."
      group_name: initial
```

Each environment stores the preprocessed partitions in its own folder, for example in `conf/local/catalog.yml`:

```yaml
"{namespace}.preprocessed_companies_dagster_partition":
  type: kedro_dagster.DagsterPartitionedDataset
  path: data/02_intermediate/local/{namespace}/preprocessed_companies/
  dataset:
    type: pandas.CSVDataset
  partition:
    type: dagster.StaticPartitionsDefinition
    partition_keys: ["10.csv","20.csv", "30.csv"]
  metadata:
      description: "Dagster partition of raw CSV file containing preprocessed companies' data."
```

Notice how the `partition_mapping` on the upstream dataset links raw files (`1.csv`, `2.csv`, `3.csv`) to downstream preprocessed files (`10.csv`, `20.csv`, `30.csv`). Static definitions are one choice: Kedro-Dagster also supports time-window and dynamic definitions, and identity and time-window mappings (see [How to Use Dagster Partitions](../how-to/use-partitions.md)).

`preprocess_companies_node` reads and writes partitioned datasets, so it runs once per partition key. It is the only node of the `companies_partitions` pipeline, whose job is a **keyed job**: its partition definition has the keys `10.csv`, `20.csv` and `30.csv`, and one run processes one key. The run for `10.csv` reads `1.csv` and writes `10.csv`.

The collector `concatenate_preprocessed_companies_partitions_node` runs in the `data_processing` job, with no key. It reads `preprocessed_companies_dagster_partition`, which gives a node that runs with no key every stored partition.

!!! note
    `DagsterPartitionedDataset` reduces to Kedro's `PartitionedDataset` when run outside of Dagster, so the pipeline remains runnable with `kedro run`. `kedro run --pipeline data_processing` does not preprocess the partitions: run both pipelines with `uv run kedro run --pipelines companies_partitions,data_processing`.

To process every key in `local`, open the job `local__price_predictor_companies_partitions_test1` in the Dagster UI, go to its **Partitions** tab, and launch a backfill of all keys. Each key runs in its own run. From the command line, run the job once per key:

```bash
mkdir -p "$HOME/dagster_home" && export DAGSTER_HOME="$HOME/dagster_home"
for key in 10.csv 20.csv 30.csv; do
  uv run dagster job execute -m kedro_dagster_example.definitions \
    -j local__price_predictor_companies_partitions_test1 \
    --tags "{\"dagster/partition\": \"$key\"}"
done
```

Without `DAGSTER_HOME`, each command stores its runs in a temporary folder that is deleted when the command exits, so the runs do not appear in the Dagster UI and the sensors do not see them. Export the same folder in the shell that runs `kedro dagster dev`.

### Order the jobs with a schedule and sensors

The `data_processing` job must run after every key of the keyed job has succeeded, and `data_science` after `data_processing`. Only the keyed jobs have a schedule: in `staging` and `prod`, each tick of `daily` (`30 2 * * *`) launches three runs of each keyed job, one per key. Two sensors of [`sensors.py`](https://github.com/stateful-y/kedro-dagster-example/blob/kedro-dagster-1.0/src/kedro_dagster_example/sensors.py) launch the jobs with no key:

1. `collect_<data_processing job>` requests one run of `data_processing` once the latest run of every key of the keyed job has succeeded and was created after the latest `data_processing` run. The latest run of each key is read in any status, so a failed key stops the collection until its latest run succeeds.
2. `train_<data_science job>` requests one run of `data_science` when a run of `data_processing` succeeds.

The sensors find the jobs by their `dagster.yml` keys. A keyed job has a key that contains `companies_partitions`, and its partners have the same key with `data_processing` and `data_science` in its place. A job with a partition definition and another key makes the code location fail to load, because no sensor would launch its partners.

`definitions.py` adds them to the definitions of the code location:

```python
sensors=[*dagster_code_location.named_sensors.values(), *build_sensors(dagster_code_location)],
```

The sensors are running by default in `staging` and `prod`, and stopped by default in `local` and `dev`. To chain the jobs in `local`, open the **Automation** page of the Dagster UI, turn on `collect_local__price_predictor_data_processing_test1` and `train_local__price_predictor_data_science_test1`, then launch a backfill of the keyed job. The Dagster daemon, which `kedro dagster dev` starts, evaluates the sensors. After a first deploy of `staging` or `prod`, start each keyed schedule once: Dagster creates new schedules stopped.

The sensors count runs of these jobs only. An asset run does not count: re-run a failed key from the **Partitions** tab of the keyed job, not from the asset page.

`DagsterNothingDataset` orders nodes inside one job. The `model_tuning` pipeline of `local` and `dev` uses it so that `log_study_node` waits for the two tuning nodes:

```yaml
"{namespace}.{variant}.tuning_node_done_{i_tuning_node}":
  type: kedro_dagster.DagsterNothingDataset
  metadata:
    description: "Placeholder output for tuning node {i_tuning_node} to enforce order."
```

These appear as `Nothing` assets in Dagster and only enforce execution dependencies.

## Custom logging integration

Kedro-Dagster unifies Kedro and Dagster logging so that logs from Kedro nodes appear in the Dagster UI. In node files, replace:

```python
from logging import getLogger
```

with:

```python
from kedro_dagster.logging import getLogger
```

!!! note
    The `getLogger` call must happen inside the node function so the Dagster context is accessible. Avoid module-level loggers.

Dagster run loggers are configured via a [`LoggerCreator`](../api/generated/kedro_dagster.dagster.LoggerCreator.md) that reads the `loggers` section of `dagster.yml`. See the [logging guide](../how-to/configure-logging.md) for full details.

## Optuna hyperparameter tuning

The example uses the [`optuna.StudyDataset`](https://docs.kedro.org/projects/kedro-datasets/en/kedro-datasets-9.0.0/api/kedro_datasets_experimental/optuna.StudyDataset/) for distributed hyperparameter optimization. Two backends are demonstrated:

- **SQLite for `local`** (stored under `data/`):

    ```yaml
    "{namespace}.{variant}.study":
      type: kedro_datasets_experimental.optuna.StudyDataset
      backend: sqlite
      database: data/06_models/local/{namespace}/{variant}/optuna.db
      study_name: "{namespace}.{variant}"
      load_args:
        sampler:
          class: TPESampler
          n_startup_trials: 2
          n_ei_candidates: 5
        pruner:
          class: NopPruner
      versioned: true
    ```

- **PostgreSQL for `dev`** (via the provided Docker Compose service):

    ```yaml
    "{namespace}.{variant}.study":
      type: kedro_datasets_experimental.optuna.StudyDataset
      backend: postgresql
      database: dev_db
      study_name: "{namespace}.{variant}"
      load_args:
        sampler:
          class: TPESampler
          n_startup_trials: 2
          n_ei_candidates: 5
        pruner:
          class: NopPruner
      versioned: true
      credentials: dev_optuna
    ```

For the `dev` environment, export the connection variables, which the Kedro catalog and the container read, then start Postgres:

```bash
export POSTGRES_USER=dev_user
export POSTGRES_PASSWORD=dev_password
export POSTGRES_HOST=localhost
export POSTGRES_PORT=5432  # or another free port
docker compose -f docker/dev.docker-compose.yml up -d
```

If another program already uses port 5432, set `POSTGRES_PORT` to a free port. The container uses Postgres 19: a data volume created by an earlier Postgres version must be removed first with `docker compose -f docker/dev.docker-compose.yml down -v`.

## MLflow integration

The example is preconfigured for MLflow tracking with `kedro-mlflow`. Each environment's configuration directory includes an `mlflow.yml`. Models and metrics are tracked via Kedro-MLflow datasets, for example in `conf/local/catalog.yml`:

```yaml
"{namespace}.{variant}.regressor":
  type: kedro_mlflow.io.models.MlflowModelTrackingDataset
  flavor: mlflow.sklearn
  save_args:
    name: "{namespace}_{variant}_regressor"
  metadata:
    description: "Regressor trained for {variant} model for {namespace}."
```

and in `conf/base/catalog.yml`:

```yaml
"{namespace}.{variant}.r2_score":
  type: kedro_mlflow.io.metrics.MlflowMetricDataset
  key: "{namespace}.{variant}.r2_score"
  metadata:
    description: "R² score of the {variant} model of {namespace}, logged to MLflow."
```

`evaluate_model_node` returns the R² score of the trained model, and `r2_score` logs it to MLflow. The entry is a dataset factory, so it sets `key`: kedro-mlflow sets the key to the entry name only for entries written out in the catalog.

`split_data_node`, `train_model_node` and `evaluate_model_node` form one asset definition, whose asset is `<env>/<product>/<variant>/r2_score`, for example `local/price_predictor/test1/r2_score`. No node reads `r2_score`, so it is an asset. The `regressor` is not an asset, because `evaluate_model_node` reads it in the run that tracked it. For the same reason, these nodes run in one process: the `data_science` jobs use the `sequential` executor, and `definitions.py` passes the in-process executor, wrapped with `with_kedro_hooks`, for asset runs. If a `data_science` run fails, re-execute the whole run, not from failure: Kedro-Dagster refuses a re-execution that runs only some of the nodes that share the tracked model.

The example also shows MLflow alongside Optuna using the `MLflowCallback`, which logs Optuna trials as nested MLflow runs. The callback is added in the [tuning node](https://github.com/stateful-y/kedro-dagster-example/blob/kedro-dagster-1.0/src/kedro_dagster_example/pipelines/model_tuning/nodes.py#L72-L115). See the [MLflow integration guide](../how-to/use-mlflow.md) for more details.

## Common pitfalls

- **`Logging reference ... is not permitted`**
:   Export `KEDRO_LOGGING_MODULE_ALLOWLIST=kedro_dagster` before running Kedro commands.

- **A keyed job asks for a partition key**
:   Launch one key from the Launchpad, or a backfill from the **Partitions** tab.

- **Dev database not reachable**
:   Ensure the Docker container is running and env vars match `conf/dev/credentials.yml`.

- **UI not reflecting config changes**
:   Stop and restart `kedro dagster dev`.

- **Asset names differ from Kedro names**
:   Dots in Kedro dataset names become `__` in Dagster. See [naming conventions](../explanation/architecture.md#naming-conventions).

---

## Next steps

- **Configuration:** Explore the [configuration reference](../reference/configuration.md) for all available options.
- **API:** See the [API reference](../reference/api.md) for API and CLI details.
- **Partitions:** See [How to Use Dagster Partitions](../how-to/use-partitions.md) and [How to Upgrade from 0.8](../how-to/upgrade-from-0-8.md).
