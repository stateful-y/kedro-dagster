# How to Migrate an Existing Kedro Project

This guide shows you how to add Dagster orchestration to an existing Kedro project. Use this when you already have a working Kedro project with custom datasets, hooks, or configuration and want to run it through Dagster.

## Prerequisites

- An existing Kedro project (1.x)
- Dagster 1.10.20 or later, if the project already uses Dagster
- The project runs successfully with `kedro run`

## 1. Install Kedro-Dagster

Add the package to your project dependencies:

=== "pip"

    ```bash
    pip install kedro-dagster
    ```

=== "uv"

    ```bash
    uv add kedro-dagster
    ```

Verify the CLI is available:

```bash
kedro dagster --help
```

## 2. Initialize Dagster integration files

From your project root:

```bash
kedro dagster init
```

This creates three files:

| File | Purpose |
| ---- | ------- |
| `conf/base/dagster.yml` | Orchestration configuration (jobs, executors, schedules) |
| `src/<package>/definitions.py` | Dagster entry point that loads your project |
| `dg.toml` | Dagster `dg` CLI configuration |

If any of these files already exist (from a previous attempt), use `--force` to overwrite:

```bash
kedro dagster init --force
```

## 3. Check catalog compatibility

Most Kedro datasets work without changes. The translator wraps each dataset's `save()` and `load()` methods into Dagster IO managers automatically.

Only persisted datasets appear as assets in Dagster, plus the `DagsterNothingDataset` markers, which hold no data.

**Datasets that need attention:**

- **MemoryDataset**: works, but its value exists only in the run that writes it. A `MemoryDataset` or a dataset absent from the catalog is not an asset, and its writer and its readers form one asset definition that Dagster launches whole. Declare the dataset in the catalog with a persisted type to read it from another job or to see it as an asset.
- **Custom datasets with side effects**: if your dataset's `save()` or `load()` method interacts with external services (APIs, message queues), verify it behaves correctly when called from within a Dagster op.
- **Datasets with credentials**: credentials from `conf/<env>/credentials.yml` are loaded normally. Ensure the Dagster environment has access to the same credential files or environment variables.

## 4. Verify hooks work

Kedro hooks are preserved across the translation. If your project uses custom hooks, they will fire at the same lifecycle points in Dagster.

Test by starting the dev server and running a job:

```bash
kedro dagster dev
```

In the Dagster UI, launch a job and check the logs for your hook output.

## 5. Configure jobs

Edit `conf/base/dagster.yml` to define which pipelines become Dagster jobs:

```yaml
jobs:
  full_pipeline:
    pipeline:
      pipeline_name: __default__

  training_only:
    pipeline:
      pipeline_name: data_science
      tags: [train]
```

If you have multiple Kedro pipelines registered in `pipeline_registry.py`, each can become a separate Dagster job with its own executor and schedule.

A job must hold every node of a set linked by datasets that are not persisted, such as a `MemoryDataset`, because the value exists only in the run that writes it. A job that selects part of such a set fails to load. Add the missing nodes to the job, or persist the dataset that links them.

A project with partitioned nodes declares one job per group of nodes, and a job with a time-window partition definition takes no `cron_schedule`. A node that runs per key writes partitioned datasets, datasets that are not persisted, `DagsterNothingDataset` markers or run-scoped datasets: a persisted dataset that is not partitioned would be overwritten by each run of a backfill, so loading fails. See [How to Use Dagster Partitions](../how-to/use-partitions.md#declare-one-job-per-group-of-nodes).

## 6. Verify the translation

List all generated Dagster definitions to confirm everything translated correctly:

```bash
kedro dagster list-defs
```

Start the UI and inspect:

```bash
kedro dagster dev
```

Check that:

- Each persisted dataset appears as an asset in the asset graph, and in-memory datasets do not
- Jobs contain the correct nodes
- Parameters are visible in the job launchpad

## Common migration issues

**Problem: Node names contain invalid characters**
:   Dagster requires `^[A-Za-z0-9_]+$` for names. The translator converts dots to double underscores automatically. If names still fail, check for other special characters in your node names.

**Problem: `Job '<job>' holds '<node>' but not '<node>'`**
:   The job selects part of a set of nodes linked by datasets that are not persisted. Add the missing nodes to the job, for example with `node_names` or `tags`, or persist the datasets that link them in the catalog.

**Problem: `Node '<node>' runs per key (...) and writes '<dataset>', which is persisted and not partitioned`**
:   Each run of a backfill would overwrite the dataset. Make it a `DagsterPartitionedDataset`, write it from a node that runs with no key, or set `metadata.run_scoped: true` in its catalog entry when each run writes its own copy.

**Problem: Hook order differs from `kedro run`**
:   Hooks fire at equivalent lifecycle points, but the exact timing may differ slightly because Dagster executes ops independently. Avoid hooks that depend on execution order between unrelated nodes.

## Next steps

- **Explore the configuration:** See all available `dagster.yml` options in the [Configuration Reference](../reference/configuration.md).
- **Understand the translation:** Learn how Kedro concepts map to Dagster in [Architecture](../explanation/architecture.md).
- **Troubleshoot issues:** Consult the [Troubleshooting](../how-to/troubleshoot.md) guide for common migration problems.
