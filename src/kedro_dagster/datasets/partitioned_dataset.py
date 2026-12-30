"""Partitioned dataset implementation for Kedro-Dagster integration."""

import copy
from collections.abc import Callable, Iterable
from copy import deepcopy
from typing import Any, cast

import dagster as dg
from kedro.io.core import _load_obj
from kedro_datasets.partitions import PartitionedDataset

TYPE_KEY = "type"
SUPPORTED_DEFINITIONS = (
    dg.StaticPartitionsDefinition,
    dg.TimeWindowPartitionsDefinition,
    dg.DynamicPartitionsDefinition,
)
SUPPORTED_MAPPINGS = (
    dg.IdentityPartitionMapping,
    dg.StaticPartitionMapping,
    dg.TimeWindowPartitionMapping,
)
_DEFAULT_PACKAGES = ["dagster.", ""]


def parse_dagster_definition(
    config: dict[str, Any],
) -> tuple[type[Any], dict[str, Any]]:
    """Parse and instantiate a partition definition class using a config.

    Parameters
    ----------
    config : dict[str, Any]
        Partition definition config. Must contain a ``type`` key with a fully-qualified class
        name or a class object.

    Returns
    -------
    tuple[type[PartitionsDefinition], dict[str, Any]]
        Class object and remaining config.
    """
    config = copy.deepcopy(config)
    definition_type = config.pop(TYPE_KEY)

    class_obj: type[Any] | None = None
    error_msg = None
    if isinstance(definition_type, str):
        if len(definition_type.strip(".")) != len(definition_type):
            raise TypeError("'type' class path does not support relative paths or paths ending with a dot.")
        class_paths = (prefix + definition_type for prefix in _DEFAULT_PACKAGES)

        # Try to resolve the class by attempting a few import paths; record the last error message if all fail
        for class_path in class_paths:
            try:
                tmp, error_msg = _load_obj(class_path)  # Try to load partition class
            except TypeError:  # noqa: BLE001
                try:
                    tmp = _load_obj(class_path)
                except Exception as exc:
                    error_msg = str(exc)
                    raise TypeError(f"Error loading class '{class_path}': {error_msg}") from exc

            if tmp is not None:
                class_obj = tmp
                break

        if class_obj is None:  # If no valid class was found, raise an error
            default_error_msg = f"Class '{definition_type}' not found, is this a typo?"
            raise TypeError(f"{error_msg if error_msg else default_error_msg}")

    if class_obj is None:
        class_obj = definition_type

    return class_obj, config


class DagsterPartitionedDataset(PartitionedDataset):
    """Kedro dataset whose partitions are the partitions of a Dagster partition definition.

    In a Dagster run with a partition key, or with a range of keys, a node reads the
    partitions that the keys of the run need and writes exactly the keys of the run. A
    node runs with a key when it reads a partitioned dataset and writes one, or when it
    reads or writes this dataset and declares a partition parameter such as
    `params:partition_key`. A node linked to such a node by an in-memory dataset runs with
    the same key.

    Other nodes run with no key. A node that reads this dataset and writes no partitioned
    dataset receives every partition present in storage. A node that writes this dataset
    and reads no partitioned dataset writes every partition it returns. Outside Dagster,
    for example with `kedro run`, the dataset behaves as Kedro's `PartitionedDataset`: it
    loads every partition present in storage and saves every partition it is given.

    The partition with key `K` is stored at `path` joined with `K` followed by
    `filename_suffix`, and is read and written with the dataset configured under
    `dataset`.

    Accepted definitions, given under `partition`:

    - `StaticPartitionsDefinition`: a fixed list of keys.
    - `TimeWindowPartitionsDefinition` and its subclasses `HourlyPartitionsDefinition`,
      `DailyPartitionsDefinition`, `WeeklyPartitionsDefinition` and
      `MonthlyPartitionsDefinition`.
    - `DynamicPartitionsDefinition`: keys registered in the Dagster instance. A run with
      no key that writes partitions of this dataset registers the keys it wrote.

    Any other definition, such as a `MultiPartitionsDefinition`, is rejected when the
    dataset is built. A Dagster project then fails to load when a translated node reads or
    writes the dataset.

    Accepted mappings, given under `partition_mapping` on the upstream dataset and keyed
    by the name of the downstream dataset, or by a dataset pattern that matches it:
    `IdentityPartitionMapping`, `StaticPartitionMapping` and
    `TimeWindowPartitionMapping`. A mapping applies to the reads of this dataset by the
    node that writes the downstream dataset. With no mapping, a node reads the same key
    when the two definitions are equal, and the periods that overlap its own period when
    both are time-window definitions.

    Parameters
    ----------
    path : str
        Base path for partitions.
    dataset : dict[str, Any]
        Underlying dataset config.
    partition : dict[str, Any]
        Partition definition config or type.
    partition_mapping : dict[str, Any] or None
        Optional mappings, keyed by downstream dataset name or pattern.
    filepath_arg : str
        Arg name in underlying dataset to pass the resolved path.
    filename_suffix : str
        Optional suffix appended to partitioned filename.
    credentials : dict[str, Any] or None
        Credentials for the underlying dataset.
    load_args : dict[str, Any] or None
        Load args for the underlying dataset.
    fs_args : dict[str, Any] or None
        Filesystem args for the underlying dataset.
    overwrite : bool
        Whether `save` removes the storage location before it writes. A Dagster run with
        a key or a range of keys never removes the partitions it does not write. A
        Dagster run with no key calls `save`, as `kedro run` does, so with `overwrite`
        set to true it removes every partition that the node does not return.
    save_lazily : bool
        Whether to save lazily.
    allow_missing_partitions : bool
        Whether a read of this dataset accepts selected partitions that are missing from
        storage. When true, the reading node receives only the partitions that exist.
        When false, the run fails and names the missing keys. This replaces the
        `allow_nonexistent_upstream_partitions` argument of `TimeWindowPartitionMapping`,
        which is not accepted.
    metadata : dict[str, Any] or None
        Arbitrary metadata.

    Raises
    ------
    ValueError
        If the definition or a mapping is of a kind that is not accepted.

    See Also
    --------
    `kedro_dagster.datasets.nothing_dataset.DagsterNothingDataset` :
        Dataset with no data that orders its writer before its readers.
    `kedro_dagster.catalog.CatalogTranslator` :
        Translates these datasets into Dagster IO managers.

    Notes
    -----
    The default format of hourly keys, `%Y-%m-%d-%H:%M`, puts a colon in the file name,
    which some storage systems reject. Set `fmt` on the definition, for example
    `fmt: "%Y-%m-%d-%H%M"`, to store hourly partitions under names with no colon.

    Examples
    --------
    A static definition:

    ```yaml
    my_partitioned_dataset:
      type: kedro_dagster.DagsterPartitionedDataset
      path: data/partitions/
      dataset:
        type: pandas.CSVDataset
      filename_suffix: .csv
      partition:
        type: dagster.StaticPartitionsDefinition
        partition_keys: ["A", "B", "C"]
    ```

    A daily dataset read one day late by the node that writes `features`:

    ```yaml
    cleaned:
      type: kedro_dagster.DagsterPartitionedDataset
      path: data/02_intermediate/cleaned/
      dataset:
        type: pandas.ParquetDataset
      filename_suffix: .parquet
      partition:
        type: dagster.DailyPartitionsDefinition
        start_date: "2024-01-01"
      partition_mapping:
        features:
          type: dagster.TimeWindowPartitionMapping
          start_offset: -1
          end_offset: -1
    ```

    Renamed static keys:

    ```yaml
    upstream:
      type: kedro_dagster.DagsterPartitionedDataset
      path: data/01_raw/upstream/
      dataset:
        type: pandas.CSVDataset
      partition:
        type: dagster.StaticPartitionsDefinition
        partition_keys: ["1.csv", "2.csv"]
      partition_mapping:
        downstream:
          type: dagster.StaticPartitionMapping
          downstream_partition_keys_by_upstream_partition_key:
            1.csv: 10.csv
            2.csv: 20.csv
    ```

    Hourly keys with no colon, and a dynamic definition whose partitions may be missing:

    ```yaml
    readings:
      type: kedro_dagster.DagsterPartitionedDataset
      path: data/01_raw/readings/
      dataset:
        type: pandas.CSVDataset
      filename_suffix: .csv
      partition:
        type: dagster.HourlyPartitionsDefinition
        start_date: "2024-01-01-0000"
        fmt: "%Y-%m-%d-%H%M"

    files:
      type: kedro_dagster.DagsterPartitionedDataset
      path: data/01_raw/files/
      dataset:
        type: pickle.PickleDataset
      partition:
        type: dagster.DynamicPartitionsDefinition
        name: files
      allow_missing_partitions: true
    ```
    """

    def __init__(
        self,
        *,
        path: str,
        dataset: dict[str, Any],
        partition: dict[str, Any],
        partition_mapping: dict[str, Any] | None = None,
        filepath_arg: str = "filepath",
        filename_suffix: str = "",
        credentials: dict[str, Any] | None = None,
        load_args: dict[str, Any] | None = None,
        fs_args: dict[str, Any] | None = None,
        overwrite: bool = False,
        save_lazily: bool = True,
        allow_missing_partitions: bool = False,
        metadata: dict[str, Any] | None = None,
    ):
        super().__init__(
            path=path,
            dataset=dataset,
            filepath_arg=filepath_arg,
            filename_suffix=filename_suffix,
            credentials=credentials,
            load_args=load_args,
            fs_args=fs_args,
            overwrite=overwrite,
            save_lazily=save_lazily,
            metadata=metadata,
        )

        self._allow_missing_partitions = allow_missing_partitions

        partition = partition if isinstance(partition, dict) else {"type": partition}
        self._validate_partitions_definition(partition)
        self._partition_type, self._partition_config = parse_dagster_definition(partition)
        self._validate_partition_definition_type()

        self._partition_mapping: dict[str, Any] | None = None
        if partition_mapping is not None:
            self._partition_mapping = {}
            for downstream_dataset_name, downstream_partition_mapping in partition_mapping.items():
                downstream_mapping_cfg = (
                    downstream_partition_mapping
                    if isinstance(downstream_partition_mapping, dict)
                    else {"type": downstream_partition_mapping}
                )
                downstream_partition_mapping_type, downstream_partition_mapping_config = parse_dagster_definition(
                    downstream_mapping_cfg
                )
                self._validate_partition_mapping_type(downstream_partition_mapping_type, downstream_dataset_name)
                self._partition_mapping[downstream_dataset_name] = {
                    "type": downstream_partition_mapping_type,
                    "config": downstream_partition_mapping_config,
                }

    def _validate_partitions_definition(self, partition: dict[str, Any]) -> None:
        """Validate minimal structure for partition definition.

        Parameters
        ----------
        partition : dict[str, Any]
            Partition definition config.
        """
        if "type" not in partition:
            raise ValueError("Partition definition must contain the 'type' key.")

    def _validate_partition_definition_type(self) -> None:
        """Validate that the partition definition is of a supported kind.

        Raises
        ------
        ValueError
            If the definition is not a static, time-window or dynamic definition.
        """
        if not (isinstance(self._partition_type, type) and issubclass(self._partition_type, SUPPORTED_DEFINITIONS)):
            name = getattr(self._partition_type, "__name__", str(self._partition_type))
            raise ValueError(
                f"Partition definition '{name}' is not supported. Supported kinds: `StaticPartitionsDefinition`, "
                "`TimeWindowPartitionsDefinition` and its subclasses (such as `HourlyPartitionsDefinition`, "
                "`DailyPartitionsDefinition`, `WeeklyPartitionsDefinition` and `MonthlyPartitionsDefinition`), "
                "and `DynamicPartitionsDefinition`."
            )

    def _validate_partition_mapping_type(self, mapping_type: type, downstream_dataset_name: str) -> None:
        """Validate that only supported partition mappings are used.

        Parameters
        ----------
        mapping_type : type
            The partition mapping class.
        downstream_dataset_name : str
            Name of the downstream dataset.

        Raises
        ------
        ValueError
            If partition mapping type is not supported.
        """
        if not (isinstance(mapping_type, type) and issubclass(mapping_type, SUPPORTED_MAPPINGS)):
            name = getattr(mapping_type, "__name__", str(mapping_type))
            raise ValueError(
                f"Partition mapping type '{name}' for downstream dataset '{downstream_dataset_name}' is not "
                "supported. Supported mappings: `IdentityPartitionMapping`, `StaticPartitionMapping` and "
                "`TimeWindowPartitionMapping`."
            )

    def _get_partitions_definition(self) -> dg.PartitionsDefinition:
        """Instantiate and return the Dagster partitions definition.

        Returns
        -------
        PartitionsDefinition
            Instantiated partitions definition.
        """
        try:
            partition_def = self._partition_type(**self._partition_config)
        except Exception as exc:
            raise ValueError(
                f"Failed to instantiate partitions definition "
                f"'{self._partition_type.__name__}' with config: {self._partition_config}"
            ) from exc

        return partition_def

    def _get_partition_mappings(self) -> dict[str, dg.PartitionMapping] | None:
        """Instantiate and return configured partition mappings, if any.

        Returns
        -------
        dict[str, PartitionMapping] or None
            Mapping per downstream dataset or ``None``.
        """
        if self._partition_mapping is None:
            return None

        partition_mappings: dict[str, dg.PartitionMapping] = {}
        for (
            downstream_dataset_name,
            downstream_partition_mapping_info,
        ) in self._partition_mapping.items():
            # downstream_partition_mapping_info["type"] is a class object; cast it for typing
            partition_mapping_type = cast(
                type[dg.PartitionMapping],
                downstream_partition_mapping_info["type"],
            )
            partition_mapping_config: dict[str, Any] = downstream_partition_mapping_info["config"]

            try:
                partition_mapping = partition_mapping_type(**partition_mapping_config)
            except Exception as exc:
                raise ValueError(
                    f"Failed to instantiate partition mapping "
                    f"'{downstream_partition_mapping_info['type'].__name__}' "
                    f"with config: {downstream_partition_mapping_info['config']}"
                ) from exc

            partition_mappings[downstream_dataset_name] = partition_mapping

        return partition_mappings

    @property
    def allow_missing_partitions(self) -> bool:
        """Whether a read of this dataset accepts partitions that are missing from storage."""
        return self._allow_missing_partitions

    def load_partitions(self, keys: Iterable[str]) -> dict[str, Callable[[], Any]]:
        """Return a loader for each requested partition, without listing the storage location.

        Parameters
        ----------
        keys : Iterable[str]
            Partition keys to load.

        Returns
        -------
        dict[str, Callable[[], Any]]
            Map of partition key to the `load` method of the dataset of that partition.
        """
        return {key: self._partition_dataset(key).load for key in keys}

    def missing_partitions(self, keys: Iterable[str]) -> list[str]:
        """Return the requested keys whose partition does not exist in storage.

        Parameters
        ----------
        keys : Iterable[str]
            Partition keys to check, with one existence check each. The cached listings
            of their folders are cleared first, so that a partition written by another
            process is found.

        Returns
        -------
        list[str]
            Missing keys, in the order given.
        """
        self._invalidate_caches()
        filesystem = self._filesystem
        paths = {key: self._partition_to_path(key) for key in keys}
        # `_invalidate_caches` clears the listing of `path` only, and some filesystems cache it
        # under a path with no protocol. A key with a `/` is stored in a sub-folder.
        for folder in {path.rpartition(self._sep)[0] for path in paths.values()}:
            filesystem.invalidate_cache(folder)
        return [key for key, path in paths.items() if not filesystem.exists(path)]

    def save_partitions(self, data: dict[str, Any]) -> None:
        """Write each partition at its own path, leaving every other partition in place.

        Unlike `save`, this never removes the storage location, also when
        `overwrite` is true, so that a run that writes some keys keeps the others.

        Parameters
        ----------
        data : dict[str, Any]
            Map of partition key to data, or to a callable that returns the data when
            `save_lazily` is true.
        """
        for key, partition_data in sorted(data.items()):
            if callable(partition_data) and self._save_lazily:
                partition_data = partition_data()  # noqa: PLW2901
            self._partition_dataset(key).save(partition_data)
        self._invalidate_caches()

    def _partition_dataset(self, key: str) -> Any:
        """Build the underlying dataset of one partition.

        Parameters
        ----------
        key : str
            Partition key, stored at `path` joined with the key and `filename_suffix`.

        Returns
        -------
        AbstractDataset
            The dataset configured under `dataset`, pointing at that partition.
        """
        kwargs = deepcopy(self._dataset_config)
        kwargs[self._filepath_arg] = self._join_protocol(self._partition_to_path(key))
        return self._dataset_type(**kwargs)

    def save(self, data: dict[str, Any]) -> None:
        """Save every partition it is given, as Kedro's `PartitionedDataset` does.

        The keys are not checked against the partition definition, so that `kedro run`
        can write the key of a period that has not ended. In a Dagster run with no key,
        the IO manager checks the keys before it calls this method.

        Parameters
        ----------
        data : dict[str, Any]
            Map of partition key to data.

        Raises
        ------
        TypeError
            If `data` is not a dictionary.
        """
        if not isinstance(data, dict):
            raise TypeError(f"Expected data to be a dict mapping partition keys to data, but got: {type(data)}")
        super().save(data)

    def _describe(self) -> dict[str, Any]:
        """Return a JSON-serializable description of the dataset configuration.

        Returns
        -------
        dict[str, Any]
            Description including dataset, partition, and mapping metadata.
        """
        partitioned_dataset_description = super()._describe()

        clean_partition_config = (
            dict(self._partition_config.items()) if isinstance(self._partition_config, dict) else self._partition_config
        )

        partitioned_dataset_description = partitioned_dataset_description | {
            "partition_type": self._partition_type.__name__,
            "partition_config": clean_partition_config,
            "allow_missing_partitions": self._allow_missing_partitions,
        }

        if self._partition_mapping is not None:
            for downstream_dataset_name, downstream_partition_mapping_info in self._partition_mapping.items():
                downstream_partition_config: dict[str, Any] = downstream_partition_mapping_info["config"]
                clean_downstream_partition_mapping_config = (
                    dict(downstream_partition_config.items())
                    if isinstance(downstream_partition_config, dict)
                    else downstream_partition_config
                )

                partitioned_dataset_description = partitioned_dataset_description | {
                    downstream_dataset_name: {
                        "partition_mapping": downstream_partition_mapping_info["type"].__name__,
                        "partition_mapping_config": clean_downstream_partition_mapping_config,
                    }
                }
        return partitioned_dataset_description  # type: ignore[no-any-return]

    def __repr__(self) -> str:
        """Return a human-friendly representation of the dataset."""
        object_description = self._describe()

        # Dummy object to call _pretty_repr
        # Only clean_dataset_config parameters are exposed
        kwargs = deepcopy(self._dataset_config)
        kwargs[self._filepath_arg] = ""
        dataset = self._dataset_type(**kwargs)

        object_description_repr = {
            "filepath": object_description["path"],
            "dataset": dataset._pretty_repr(object_description["dataset_config"]),
            "partition": dataset._pretty_repr(object_description["partition_config"]),
        }

        # Render partition mappings (if any) from the description
        if self._partition_mapping:
            mapping_repr: dict[str, Any] = {}
            for downstream_dataset_name in self._partition_mapping:
                downstream_desc = object_description.get(downstream_dataset_name)
                if isinstance(downstream_desc, dict) and "partition_mapping_config" in downstream_desc:
                    mapping_repr[downstream_dataset_name] = dataset._pretty_repr(
                        downstream_desc["partition_mapping_config"]
                    )
            if mapping_repr:
                object_description_repr["partition_mapping"] = mapping_repr

        return self._pretty_repr(object_description_repr)  # type: ignore[no-any-return]
