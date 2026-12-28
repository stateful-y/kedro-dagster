# Datasets

Custom dataset implementations for Kedro-Dagster integration.

## DagsterNothingDataset

::: kedro_dagster.datasets.DagsterNothingDataset
    options:
      skip_local_inventory: true

## DagsterPartitionedDataset

A catalog entry of this type gives a Dagster partition definition to a Kedro dataset. Each partition is one file or folder under `path`, and a Dagster run reads and writes the partitions of its key. The [partitions how-to](../how-to/use-partitions.md) shows how to build jobs and backfills on top of it.

::: kedro_dagster.datasets.DagsterPartitionedDataset
    options:
      skip_local_inventory: true
