"""Translate Kedro catalog datasets into Dagster IO managers.

This module inspects the Kedro catalog to create Dagster IO managers capable of
loading/saving datasets, while invoking Kedro dataset hooks. The IO managers read
and write partitions according to the load-time partition plan. The module also
provides `kedro_memory_io_manager`, which passes in-memory values between steps.

See Also
--------
`kedro_dagster.nodes.NodeTranslator` :
    Translates Kedro nodes into Dagster ops and assets.
`kedro_dagster.pipelines.PipelineTranslator` :
    Translates Kedro pipelines into Dagster jobs.
"""

import base64
import json
import pickle
import re
from collections.abc import Iterable, Mapping, Sequence
from logging import getLogger
from os import PathLike
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

import dagster as dg
from kedro.io import MemoryDataset
from kedro.pipeline import Pipeline
from pydantic import ConfigDict, create_model

from kedro_dagster._partitions import default_partition_mapping, is_tracking_dataset, resolve_upstream_keys
from kedro_dagster.datasets.partitioned_dataset import DagsterPartitionedDataset
from kedro_dagster.utils import (
    _create_pydantic_model_from_dict,
    _is_param_name,
    describe_partitions_definition,
    format_dataset_name,
    format_node_name,
    get_asset_key_from_dataset_name,
    get_dataset_from_catalog,
    get_mlflow_run_metadata,
    is_nothing_asset_name,
    unformat_asset_name,
)

if TYPE_CHECKING:
    from kedro.io import AbstractDataset, CatalogProtocol
    from kedro.pipeline.node import Node
    from pluggy import PluginManager
    from pydantic import BaseModel

    from kedro_dagster._partitions import PartitionPlan

LOGGER = getLogger(__name__)

_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _json_safe(value: Any) -> Any:
    """Best-effort conversion of ``value`` into a JSON-serialisable structure.

    Kedro table previews are ``dict`` payloads that may hold non-serialisable
    objects (e.g. ``datetime``/``Timestamp`` values), so we coerce those to
    strings rather than letting Dagster fail when it stores the metadata.
    """
    return json.loads(json.dumps(value, default=str))


def _resolve_preview_type(preview_method: Any) -> "str | None":
    """Return the Kedro preview type name declared by a ``preview()`` method.

    Kedro's preview types are ``NewType`` aliases, so the concrete value is only
    ever a ``str`` or ``dict`` at runtime and cannot be told apart by type. The
    intended rendering is carried by the ``preview()`` return annotation instead
    (``TablePreview``, ``ImagePreview``, ``JSONPreview``, ``PlotlyPreview``,
    ``HTMLPreview``), matching how Kedro-Viz dispatches previews.
    """
    annotation = getattr(preview_method, "__annotations__", {}).get("return")
    if annotation is None:
        return None
    name = getattr(annotation, "__name__", None) or str(annotation)
    return name.rsplit(".", 1)[-1]


def _json_metadata(preview: Any) -> dg.MetadataValue:
    """Render a structured preview as JSON metadata, coercing awkward values."""
    try:
        return dg.MetadataValue.json(_json_safe(preview))
    except (TypeError, ValueError):
        return dg.MetadataValue.text(str(preview))


def _image_preview_metadata(preview: str) -> dg.MetadataValue:
    """Render a Kedro ``ImagePreview`` (base64 of the saved file) as Dagster metadata.

    ``MatplotlibDataset.preview()`` base64-encodes the raw saved bytes, so the format
    follows ``save_args["format"]``/the filepath suffix and may be PNG, JPEG, GIF, WEBP,
    SVG or PDF rather than always PNG. Sniff the decoded magic bytes to pick the right
    media type instead of assuming PNG (which would corrupt every non-PNG image). PDF
    cannot be inlined as a markdown image, so surface it as a data-URI link; anything we
    cannot identify falls back to the historical PNG assumption.
    """
    try:
        header = base64.b64decode(preview[:48], validate=False)
    except (ValueError, TypeError):
        return dg.MetadataValue.md(f"![preview](data:image/png;base64,{preview})")

    stripped = header.lstrip()
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        media_type = "image/png"
    elif header.startswith(b"\xff\xd8\xff"):
        media_type = "image/jpeg"
    elif header.startswith((b"GIF87a", b"GIF89a")):
        media_type = "image/gif"
    elif header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        media_type = "image/webp"
    elif stripped.startswith((b"<?xml", b"<svg")):
        media_type = "image/svg+xml"
    elif header.startswith(b"%PDF"):
        return dg.MetadataValue.md(f"[preview.pdf](data:application/pdf;base64,{preview})")
    else:
        media_type = "image/png"

    return dg.MetadataValue.md(f"![preview](data:{media_type};base64,{preview})")


def _metadata_value_from_preview(preview: Any, preview_type: "str | None") -> dg.MetadataValue:
    """Convert a Kedro dataset preview into a Dagster metadata value.

    Dispatches on the declared ``preview_type`` (see :func:`_resolve_preview_type`)
    so images, raw JSON and tables each render correctly in Dagit, falling back to
    a structural check when no annotation is available.
    """
    if preview_type == "ImagePreview" and isinstance(preview, str):
        return _image_preview_metadata(preview)

    if preview_type == "HTMLPreview" and isinstance(preview, str):
        return dg.MetadataValue.md(preview)

    if preview_type == "JSONPreview" and isinstance(preview, str):
        # Raw JSON text; parse it so Dagit shows a structured, collapsible view.
        try:
            return dg.MetadataValue.json(json.loads(preview))
        except (TypeError, ValueError):
            return dg.MetadataValue.md(f"```json\n{preview}\n```")

    if isinstance(preview, str) and preview_type not in ("TablePreview", "PlotlyPreview"):
        return dg.MetadataValue.md(preview)

    return _json_metadata(preview)


def _get_dataset_preview_metadata(dataset: "AbstractDataset") -> dict[str, dg.MetadataValue]:
    """Return Dagster metadata containing a Kedro dataset preview when available.

    ``preview()`` re-reads the dataset from storage, which runs on every save, so
    previewing large datasets can be expensive. This honours the same per-dataset
    ``kedro-viz`` metadata convention used by Kedro-Viz to let users opt out or
    tune previews without touching pipeline code::

        my_dataset:
          type: pandas.CSVDataset
          filepath: ...
          metadata:
            kedro-viz:
              preview: false          # skip preview entirely (e.g. large data)
              preview_args:
                nrows: 5              # forwarded to preview()
    """
    preview = getattr(dataset, "preview", None)
    if not callable(preview):
        return {}

    viz_metadata = (getattr(dataset, "metadata", None) or {}).get("kedro-viz", {}) or {}
    if viz_metadata.get("preview") is False:
        return {}
    preview_args = viz_metadata.get("preview_args") or {}

    preview_value = preview(**preview_args)
    if preview_value is None:
        return {}

    preview_type = _resolve_preview_type(preview)
    return {"kedro_dataset_preview": _metadata_value_from_preview(preview_value, preview_type)}


def _format_partition_keys(keys: list[str]) -> str:
    """Join partition keys in single quotes with control characters escaped, or return `no key` when there are none."""
    escaped = [_CONTROL_CHARACTER.sub(lambda match: repr(match[0])[1:-1], key) for key in keys]
    return ", ".join(f"'{key}'" for key in escaped) if escaped else "no key"


def _order_keys(keys: Iterable[str], partitions_def: dg.PartitionsDefinition) -> list[str]:
    """Return the keys that Dagster resolved for an asset, in an order that is the same in every process.

    Dagster returns the keys of a time-window definition in order, and the keys of another
    definition as a set. Static keys get the order of the definition, and dynamic keys the
    alphabetical order.
    """
    if isinstance(partitions_def, dg.TimeWindowPartitionsDefinition):
        return list(keys)
    static_keys = (
        partitions_def.get_partition_keys() if isinstance(partitions_def, dg.StaticPartitionsDefinition) else []
    )
    ranks = {key: rank for rank, key in enumerate(static_keys)}
    return sorted(keys, key=lambda key: (ranks.get(key, len(ranks)), key))


def _is_outside_dataset_path(key: str) -> bool:
    """Whether a partition key can lead outside the dataset path.

    Such a key is an absolute path, has a `..` segment, or contains a control character.
    The URL parser that reads a dataset path with a protocol removes tabs and newlines, so
    a segment made of two dots and a tab becomes `..` after this check.
    """
    path = key.replace("\\", "/")
    return (
        path.startswith("/")
        or PureWindowsPath(key).is_absolute()
        or ".." in path.split("/")
        or _CONTROL_CHARACTER.search(key) is not None
    )


def _describe_run_keys(keys: list[str]) -> str:
    """Describe the keys of a run: the run key, or the bounds of a range."""
    if len(keys) == 1:
        return f"the run key '{keys[0]}'"
    return f"the {len(keys)} keys of the range '{keys[0]}' to '{keys[-1]}'"


def _get_step_partition_key_range(context: dg.InputContext | dg.OutputContext) -> dg.PartitionKeyRange | None:
    """Return the range of keys of a range run, from the step context, or `None`.

    A range run has both range tags and no ``dagster/partition`` tag. A context
    built outside a run has no step context and gives `None`.
    """
    try:
        step_context = context.step_context
    except dg.DagsterInvariantViolationError:
        return None
    if step_context.has_partition_key or not step_context.has_partition_key_range:
        return None
    return step_context.partition_key_range


class _DatasetAccess:
    """Read and write one Kedro dataset for the IO manager of a Dagster run.

    In a run with a partition key, a `DagsterPartitionedDataset` is read for the keys that
    the resolved mapping selects and written for the run key only. In a range run, it is
    read for the union of the selections of the keys of the range and written for exactly
    those keys. An op that is not a Kedro node, such as a hand-written `@dg.asset`, reads
    and writes the keys that Dagster resolves from its own asset. Every other access loads
    or saves the whole dataset.
    """

    def __init__(
        self,
        dataset: "AbstractDataset",
        dataset_name: str,
        nodes: dict[str, "Node"],
        partition_plan: "PartitionPlan | None",
        asset_key: dg.AssetKey,
        mlflow_config: "BaseModel | None",
    ):
        self.dataset = dataset
        self.dataset_name = dataset_name
        self.nodes = nodes
        self.groups = partition_plan.grouping.groups if partition_plan is not None else {}
        self.mappings = partition_plan.mappings if partition_plan is not None else {}
        self.asset_key = asset_key
        self.mlflow_config = mlflow_config
        self.partitions_def = (
            dataset._get_partitions_definition() if isinstance(dataset, DagsterPartitionedDataset) else None
        )
        self.links_nodes = is_tracking_dataset(dataset) and (
            partition_plan is None or dataset_name not in partition_plan.persisted
        )

    def node(self, context: dg.InputContext | dg.OutputContext) -> "Node | None":
        """Return the Kedro node of the op that reads or writes the dataset."""
        return self.nodes.get(context.op_def.name)

    def run_keys(self, context: dg.InputContext | dg.OutputContext, node: "Node | None") -> list[str] | None:
        """Return the keys that the run covers for a node of a key group, or `None` for a run with no key.

        A run with a key covers that key. A range run covers every key of its
        range, which the step context of the run gives, expanded with the
        definition of the node's group. For an op that is not a Kedro node, the
        keys are those that Dagster resolves for the output from the op's own
        asset, and `None` when the output has no asset partitions.
        """
        if node is None:
            if isinstance(context, dg.OutputContext) and context.has_asset_partitions:
                return _order_keys(context.asset_partition_keys, context.asset_partitions_def)
            return None
        group_def = self.groups.get(node.name)
        if group_def is None:
            return None
        if context.has_partition_key:
            return [context.partition_key]
        key_range = _get_step_partition_key_range(context)
        if key_range is None:
            return None
        return list(group_def.get_partition_keys_in_range(key_range))

    def load(self, context: dg.InputContext, node: "Node | None") -> Any:
        """Load the partitions that the run's keys need, or every stored partition in a run with no key."""
        if node is None:
            return self._load_for_op(context)
        dataset, upstream_def = self.dataset, self.partitions_def
        keys = self.run_keys(context, node)
        group_def = self.groups.get(node.name)
        if (
            keys is None
            or group_def is None
            or upstream_def is None
            or not isinstance(dataset, DagsterPartitionedDataset)
        ):
            return dataset.load()

        mapping = self.mappings.get((node.name, self.dataset_name))
        if mapping is None:
            mapping = default_partition_mapping(group_def, upstream_def)
        instance = context.instance if isinstance(upstream_def, dg.DynamicPartitionsDefinition) else None
        selection = resolve_upstream_keys(group_def, upstream_def, mapping, keys, instance=instance)
        self._check_key_paths([*selection.expected, *selection.missing])
        missing = [*selection.missing, *dataset.missing_partitions(selection.expected)]
        requested = len(selection.expected) + len(selection.missing)

        if not dataset.allow_missing_partitions:
            if missing:
                raise ValueError(
                    f"Node '{node.name}' reads {requested} partition(s) of '{self.dataset_name}' for "
                    f"{_describe_run_keys(keys)}, and {len(missing)} of them are missing: {_format_partition_keys(missing)}. "
                    f"Write these partitions first, or set `allow_missing_partitions: true` in the catalog entry of "
                    f"'{self.dataset_name}' to read only the partitions that exist."
                )
            if requested == 0 and not isinstance(mapping, dg.TimeWindowPartitionMapping):
                raise ValueError(
                    f"Node '{node.name}' reads no partition of '{self.dataset_name}' for "
                    f"{_describe_run_keys(keys)}: the partition mapping selects none. Map the key under "
                    f"`partition_mapping`, or set `allow_missing_partitions: true` in the catalog entry of "
                    f"'{self.dataset_name}'."
                )
        return dataset.load_partitions([key for key in selection.expected if key not in missing])

    def _load_for_op(self, context: dg.InputContext) -> Any:
        """Load the partitions that an op that is not a Kedro node needs.

        Dagster resolves the keys from the op's own asset, with the partition mapping
        declared on its `AssetIn`. The op reads every stored partition when it belongs to
        no asset, or when its asset has no partition definition. Dagster reports keys of
        the dataset's definition for such an input too, so they are not used. The op also
        reads every stored partition when the asset of the dataset has no partition
        definition, because a node that runs with no key writes it: Dagster then resolves
        no keys, and no partition is reported as missing.
        """
        dataset = self.dataset
        if not isinstance(dataset, DagsterPartitionedDataset) or not context.has_asset_partitions:
            return dataset.load()
        try:
            asset = context.step_context.assets_def
        except dg.DagsterInvariantViolationError:  # A context built outside a run.
            asset = None
        if asset is None or asset.partitions_def is None:
            return dataset.load()

        keys = _order_keys(context.asset_partition_keys, context.asset_partitions_def)
        self._check_key_paths(keys)
        missing = dataset.missing_partitions(keys)
        if not dataset.allow_missing_partitions:
            if missing:
                raise ValueError(
                    f"Op '{context.op_def.name}' reads {len(keys)} partition(s) of '{self.dataset_name}', and "
                    f"{len(missing)} of them are missing: {_format_partition_keys(missing)}. Write these partitions "
                    f"first, or set `allow_missing_partitions: true` in the catalog entry of '{self.dataset_name}' to "
                    "read only the partitions that exist."
                )
            mapping = asset.get_partition_mapping_for_dep(context.asset_key)
            if not keys and isinstance(mapping, dg.IdentityPartitionMapping | dg.StaticPartitionMapping):
                raise ValueError(
                    f"Op '{context.op_def.name}' reads no partition of '{self.dataset_name}': the partition mapping "
                    "of its asset selects none. Map the key in the `partition_mapping` of the `AssetIn`, or set "
                    f"`allow_missing_partitions: true` in the catalog entry of '{self.dataset_name}'."
                )
        return dataset.load_partitions([key for key in keys if key not in missing])

    def save(self, context: dg.OutputContext, node: "Node | None", obj: Any) -> None:
        """Save the partitions that the node returned, after checking them against the run's keys.

        A keyed or range run fails unless the node returned exactly its keys. A run
        with no key, and a keyed or range run of an op that is not a Kedro node,
        fail when the node or op returned a key that the static or time-window
        definition of the dataset lacks. Such an op can have a partition
        definition of its own. A dynamic definition accepts any key. Every run fails on a key that is not a string, or that can be
        stored outside the dataset path. A run that fails one of these checks
        writes no partition.
        """
        keys = self.run_keys(context, node)
        if not isinstance(self.dataset, DagsterPartitionedDataset):
            self.dataset.save(obj)
            self._record_materializations(context, keys, [])
            return
        written = list(obj) if isinstance(obj, dict) else []
        writer = f"Node '{node.name}'" if node else f"Op '{context.op_def.name}'"
        self._check_key_types(writer, written, keys)
        self._check_key_paths(written)
        if keys is not None:
            if not isinstance(obj, dict) or set(written) != set(keys):
                if len(keys) == 1:
                    raise ValueError(
                        f"{writer} returned the keys {_format_partition_keys(written)} for "
                        f"'{self.dataset_name}', but the run for the key {_format_partition_keys(keys)} writes exactly "
                        "that key. Return a dictionary whose only key is the run key."
                    )
                absent = [key for key in keys if key not in written]
                extra = [key for key in written if key not in keys]
                raise ValueError(
                    f"{writer} returned {len(written)} keys for '{self.dataset_name}', but the run "
                    f"for {_describe_run_keys(keys)} writes exactly those keys. Missing: "
                    f"{_format_partition_keys(absent)}. Not in the range: {_format_partition_keys(extra)}. Return a "
                    "dictionary with one entry per key of the range."
                )
            if node is None:
                self._check_definition_keys(writer, written)
            self.dataset.save_partitions(obj)
        else:
            self._check_definition_keys(writer, written)
            self.dataset.save(obj)
            self._register_dynamic_keys(context, written)
        self._record_materializations(context, keys, written)

    def _check_key_types(self, writer: str, written: list[Any], keys: list[str] | None) -> None:
        """Raise an error when a node returned partition keys that are not strings, such as dates."""
        invalid = [repr(key) for key in written if not isinstance(key, str)]
        if invalid:
            expected = f" The run writes {_describe_run_keys(keys)}." if keys else ""
            raise ValueError(
                f"{writer} returned partition keys that are not strings for '{self.dataset_name}': "
                f"{', '.join(invalid)}.{expected} Return a dictionary whose keys are strings."
            )

    def _check_key_paths(self, keys: list[str]) -> None:
        """Raise an error when a partition key can be stored outside the dataset path."""
        outside = [key for key in keys if _is_outside_dataset_path(key)]
        if outside:
            raise ValueError(
                f"The partition keys {_format_partition_keys(outside)} of '{self.dataset_name}' are absolute paths, "
                "have a '..' segment or contain a control character such as a tab, so they can be stored outside the "
                "dataset path. Use keys that name a location under the path."
            )

    def _check_definition_keys(self, writer: str, keys: list[str]) -> None:
        """Raise an error when a writer returned keys that the static or time-window definition of the dataset lacks.

        A time-window definition holds the key of a period only once the period has
        ended. A dynamic definition is not checked: the run registers its new keys.
        """
        if self.partitions_def is None or isinstance(self.partitions_def, dg.DynamicPartitionsDefinition):
            return
        invalid = [key for key in keys if not self.partitions_def.has_partition_key(key)]
        if invalid:
            raise ValueError(
                f"{writer} returned the keys {_format_partition_keys(invalid)} for '{self.dataset_name}', "
                f"which are not keys of its partition definition "
                f"({describe_partitions_definition(self.partitions_def)}). Return only keys of the definition."
            )

    def _register_dynamic_keys(self, context: dg.OutputContext, written: list[str]) -> None:
        """Register the keys that a run with no key wrote to a dynamic definition."""
        if not isinstance(self.partitions_def, dg.DynamicPartitionsDefinition) or not written:
            return
        name = self.partitions_def.name
        if name is None:  # A definition built from a function has no registered keys.
            return
        try:
            instance = context.step_context.instance
        except dg.DagsterInvariantViolationError:
            context.log.warning(f"No Dagster instance: the keys written to '{self.dataset_name}' are not registered.")
            return
        new_keys = [key for key in written if not instance.has_dynamic_partition(name, key)]
        if new_keys:
            instance.add_dynamic_partitions(name, new_keys)

    def _record_materializations(self, context: dg.OutputContext, keys: list[str] | None, written: list[str]) -> None:
        """Record the materializations of a write.

        A dataset that links nodes is not an asset and records nothing. In a job
        run, a run with a key records one event per key it covers, and a run with
        no key records one event with no key. When a run with no key wrote
        partitions, which only a writer of all keys does, its event lists them in
        the ``written_keys`` metadata: the asset of such a dataset is
        unpartitioned, and Dagster's asset backfill fails on an event with a key
        for it. In an asset run, Dagster records the event of the output, and
        this method only adds the MLflow run metadata and ``written_keys`` to it.
        """
        if self.links_nodes:
            return
        run_metadata = get_mlflow_run_metadata(self.mlflow_config)
        metadata: dict[str, Any] = (
            {**run_metadata, "mlflow_run_url": dg.MetadataValue.url(run_metadata["mlflow_run_url"])}
            if run_metadata is not None
            else {}
        )
        if self.partitions_def is not None and keys is None:
            metadata["written_keys"] = dg.MetadataValue.json(written)

        if context.has_asset_key:
            # Dagster records the asset run's own event, for the run's key or with no key.
            if metadata:
                context.add_output_metadata(metadata)
            return

        partitions: list[str | None] = [None]
        if keys is not None:
            # A partitioned dataset records the keys in the order the node wrote them.
            partitions = list(written) if self.partitions_def is not None else list(keys)
        for partition in partitions:
            context.log_event(
                dg.AssetMaterialization(asset_key=self.asset_key, partition=partition, metadata=metadata or None)
            )


KEDRO_MEMORY_IO_MANAGER_KEY = "kedro_memory_io_manager"


class KedroMemoryIOManager(dg.IOManager):
    """IO manager that passes the values of in-memory datasets between the steps of a run.

    A ``MemoryDataset`` or a dataset absent from the catalog has no Kedro IO
    manager. This IO manager stores its value as a pickle file at
    ``<base_path>/<run id>/<step key>/<output name>.pickle``, read and written
    with fsspec. It ignores partition keys and ranges, because one run covers
    one key or one range. A step that reads the value loads it from the run
    that produced it, which in a re-execution from failure is the earlier run
    whose step wrote it.

    Parameters
    ----------
    base_path : str
        Local folder or fsspec URL under which the values are stored.
    storage_options : Mapping[str, Any] or None
        fsspec storage options, from the ``credentials.yml`` entry named by
        ``memory_storage.credentials``.

    See Also
    --------
    `kedro_dagster.config.models.MemoryStorageOptions` :
        The ``memory_storage`` block of ``dagster.yml`` that sets the base path.
    """

    def __init__(self, base_path: str, storage_options: Mapping[str, Any] | None = None) -> None:
        from fsspec.core import url_to_fs

        self._fs, root = url_to_fs(str(base_path), **dict(storage_options or {}))
        self._root = root.rstrip("/")

    def _path(self, identifier: Sequence[str]) -> str:
        """Return the path of the pickle file of a value, from the identifier of its output."""
        return "/".join([self._root, *identifier]) + ".pickle"

    def _display(self, path: str) -> str:
        """Return a path as the user wrote the base path: with its protocol, unless it is local."""
        protocols = (self._fs.protocol,) if isinstance(self._fs.protocol, str) else self._fs.protocol
        return path if "file" in protocols else self._fs.unstrip_protocol(path)

    def handle_output(self, context: dg.OutputContext, obj: Any) -> None:
        """Store the value under the run, the step and the output of ``context``.

        Raises
        ------
        TypeError
            If the value cannot be pickled. No file is written.
        """
        try:
            data = pickle.dumps(obj)
        except Exception as error:
            raise TypeError(
                f"The value of the in-memory dataset '{unformat_asset_name(context.name)}' cannot be pickled, so it "
                "cannot pass to the next step: kedro_memory_io_manager stores it as a pickle file. Return a value "
                "that pickle can serialize, or save the dataset with a catalog entry."
            ) from error
        path = self._path(context.get_identifier())
        self._fs.makedirs(path.rsplit("/", 1)[0], exist_ok=True)
        with self._fs.open(path, "wb") as file:
            file.write(data)

    def load_input(self, context: dg.InputContext) -> Any:
        """Load the value stored by the step that produced it.

        Raises
        ------
        ValueError
            If the input has no upstream output.
        FileNotFoundError
            If no value is stored for the input, as when the steps of a run
            run on hosts that do not share the base path.
        """
        upstream = context.upstream_output
        if upstream is None:
            raise ValueError(f"The input '{context.name}' has no upstream output to load an in-memory value from.")
        path = self._path(upstream.get_identifier())
        if not self._fs.exists(path):
            raise FileNotFoundError(
                f"No value of the in-memory dataset '{unformat_asset_name(upstream.name)}' is stored at "
                f"'{self._display(path)}'. "
                "The step that writes it stores the value under `memory_storage.base_path` of dagster.yml, or under "
                "the storage folder of the Dagster instance when it is not set. Set `memory_storage.base_path` to "
                "storage that every step of the run can reach."
            )
        with self._fs.open(path, "rb") as file:
            return pickle.load(file)  # noqa: S301 - this IO manager wrote the file in the run that produced the value.


def kedro_memory_io_manager(
    base_path: str | None = None, storage_options: Mapping[str, Any] | None = None
) -> dg.IOManagerDefinition:
    """Return the definition of `kedro_dagster.catalog.KedroMemoryIOManager`.

    The definition has no Dagster configuration, so the storage options, which
    can hold credentials, do not appear in the configuration of a resource.

    Parameters
    ----------
    base_path : str or None, optional
        Local folder or fsspec URL. ``None`` uses the storage folder of the
        Dagster instance of the run.
    storage_options : Mapping[str, Any] or None, optional
        fsspec storage options.

    Returns
    -------
    IOManagerDefinition
        IO manager definition registered under ``kedro_memory_io_manager``.
        When ``base_path`` is ``None``, initializing the resource raises a
        ``ValueError`` if the run has no Dagster instance.
    """

    # Dagster shows the name of this function as the type of the resource.
    def kedro_memory_io_manager(init_context: dg.InitResourceContext) -> KedroMemoryIOManager:
        """Create the IO manager, under the instance storage folder when no base path is set."""
        path = base_path
        if path is None:
            if init_context.instance is None:
                raise ValueError(
                    "kedro_memory_io_manager needs a Dagster instance to store in-memory values when "
                    "`memory_storage.base_path` is not set."
                )
            path = init_context.instance.storage_directory()
        return KedroMemoryIOManager(path, storage_options)

    return dg.IOManagerDefinition(
        resource_fn=kedro_memory_io_manager,
        description="Stores the values of Kedro in-memory datasets between the steps of a run.",
    )


class CatalogTranslator:
    """Translate Kedro datasets into Dagster IO managers.

    Parameters
    ----------
    catalog : CatalogProtocol
        Kedro catalog.
    pipelines : list[Pipeline]
        Kedro pipelines to consider when building IO managers.
    hook_manager : PluginManager
        Kedro hook manager used to invoke dataset hooks.
    env : str
        Kedro environment (used to namespace resource keys).
    partition_plan : PartitionPlan or None
        Result of the load-time partition step: groups, asset plans and resolved mappings.
    mlflow_config : BaseModel or None
        kedro-mlflow configuration of the Kedro context. When set, materialization events
        carry the metadata of the active MLflow run.

    See Also
    --------
    `kedro_dagster.nodes.NodeTranslator` :
        Translates Kedro nodes into Dagster ops and assets.
    `kedro_dagster.translator.KedroProjectTranslator` :
        Orchestrates the full Kedro-to-Dagster translation.
    """

    def __init__(
        self,
        catalog: "CatalogProtocol",
        pipelines: list["Pipeline"],
        hook_manager: "PluginManager",
        env: str,
        partition_plan: "PartitionPlan | None" = None,
        mlflow_config: "BaseModel | None" = None,
    ):
        self._catalog = catalog
        self._pipelines = pipelines
        self._hook_manager = hook_manager
        self._env = env
        self._partition_plan = partition_plan
        self._mlflow_config = mlflow_config

    def _create_dataset_config(self, dataset: "AbstractDataset") -> Any:
        """Create a Pydantic model class capturing dataset configuration.

        The returned class extends Dagster's ``Config`` and contains fields for
        the dataset class short name and fields from ``dataset._describe()``
        (excluding ``version``), converting ``PurePosixPath`` values to strings
        for serialization.

        Parameters
        ----------
        dataset : AbstractDataset
            Kedro dataset to introspect.

        Returns
        -------
        type[Config]
            A Pydantic model class with dataset configuration fields.

        See Also
        --------
        `kedro_dagster.catalog.CatalogTranslator._translate_dataset` :
            Uses this config to build a configurable IO manager.
        """
        params: dict[str, Any] = {"dataset": dataset.__class__.__name__}
        for param, value in dataset._describe().items():
            if param == "version":
                continue
            # Convert any path-like values to strings (preserve original separators).
            if isinstance(value, PurePosixPath | PathLike):
                params[param] = str(value)
            else:
                params[param] = value

        DatasetConfig = _create_pydantic_model_from_dict(
            name="DatasetConfig",
            params=params,
            __base__=dg.Config,
            __config__=ConfigDict(arbitrary_types_allowed=True),
        )
        return DatasetConfig

    def _translate_dataset(self, dataset: "AbstractDataset", dataset_name: str) -> dg.IOManagerDefinition:
        """Create a configurable IO manager class for a single Kedro dataset.

        Parameters
        ----------
        dataset : AbstractDataset
            Kedro dataset to wrap into an IO manager.
        dataset_name : str
            Name of the dataset in the Kedro catalog.

        Returns
        -------
        IOManagerDefinition
            IO manager of the dataset.

        See Also
        --------
        `kedro_dagster.catalog.CatalogTranslator.to_dagster` :
            Iterates over all datasets calling this method.
        `kedro_dagster.datasets.DagsterPartitionedDataset` :
            Partition-aware dataset wrapper.
        """

        DatasetConfig = self._create_dataset_config(dataset)
        access = _DatasetAccess(
            dataset=dataset,
            dataset_name=dataset_name,
            nodes={format_node_name(node.name): node for node in sum(self._pipelines, start=Pipeline([])).nodes},
            partition_plan=self._partition_plan,
            asset_key=get_asset_key_from_dataset_name(dataset_name, self._env),
            mlflow_config=self._mlflow_config,
        )
        hook_manager = self._hook_manager

        class ConfigurableDatasetIOManager(DatasetConfig, dg.ConfigurableIOManager):  # type: ignore[valid-type]
            def handle_output(self, context: dg.OutputContext, obj) -> None:  # type: ignore[no-untyped-def]
                """Persist an output through the underlying Kedro dataset.

                Invokes ``before_dataset_saved`` and ``after_dataset_saved``
                Kedro hooks when the calling op corresponds to a known Kedro
                node.
                """
                node = access.node(context)
                if node is not None:
                    context.log.info("Executing `before_dataset_saved` Kedro hook.")
                    hook_manager.hook.before_dataset_saved(dataset_name=dataset_name, data=obj, node=node)

                access.save(context, node, obj)

                try:
                    preview_metadata = _get_dataset_preview_metadata(dataset)
                except Exception as exc:
                    context.log.warning(f"Could not attach dataset preview metadata for `{dataset_name}`: {exc}")
                else:
                    if preview_metadata and hasattr(context, "add_output_metadata"):
                        context.add_output_metadata(preview_metadata)

                if node is not None:
                    context.log.info("Executing `after_dataset_saved` Kedro hook.")
                    hook_manager.hook.after_dataset_saved(dataset_name=dataset_name, data=obj, node=node)

            def load_input(self, context: dg.InputContext) -> Any:
                """Load an input through the underlying Kedro dataset.

                Invokes ``before_dataset_loaded`` and ``after_dataset_loaded``
                Kedro hooks when the calling op corresponds to a known Kedro
                node.
                """
                node = access.node(context)
                if node is not None:
                    context.log.info("Executing `before_dataset_loaded` Kedro hook.")
                    hook_manager.hook.before_dataset_loaded(dataset_name=dataset_name, node=node)

                data = access.load(context, node)

                if node is not None:
                    context.log.info("Executing `after_dataset_loaded` Kedro hook.")
                    hook_manager.hook.after_dataset_loaded(dataset_name=dataset_name, data=data, node=node)

                return data

        # Build a named IO manager class for this particular dataset type
        dataset_type_short = dataset.__class__.__name__
        ConfigurableDatasetIOManagerClass = create_model(dataset_type_short, __base__=ConfigurableDatasetIOManager)
        ConfigurableDatasetIOManagerClass.__doc__ = f"IO Manager for Kedro dataset `{dataset_name}`."

        # Instantiate without args; defaults are embedded in the DatasetConfig
        io_manager_instance = ConfigurableDatasetIOManagerClass()

        return io_manager_instance

    def to_dagster(self) -> dict[str, dg.IOManagerDefinition]:
        """Generate the IO managers of the Kedro datasets referenced by the pipelines.

        Returns
        -------
        dict[str, IOManagerDefinition]
            IO manager of each persisted dataset, keyed
            ``<env>__<dataset>_io_manager``.

        Notes
        -----
        One IO manager is created per dataset by the private
        ``_translate_dataset`` method.
        """
        LOGGER.info("Translating Kedro catalog to Dagster IO managers...")
        named_io_managers: dict[str, dg.IOManagerDefinition] = {}

        for dataset_name in sum(self._pipelines, start=Pipeline([])).datasets():
            if _is_param_name(dataset_name) or is_nothing_asset_name(self._catalog, dataset_name):
                continue

            LOGGER.debug(f"Translating dataset '{dataset_name}'...")
            asset_name = format_dataset_name(dataset_name)
            dataset = get_dataset_from_catalog(self._catalog, dataset_name)
            if dataset is None:
                LOGGER.debug(
                    f"Dataset `{dataset_name}` not in catalog. Its value passes between steps through `kedro_memory_io_manager`."
                )
                continue

            if isinstance(dataset, MemoryDataset):
                continue

            named_io_managers[f"{self._env}__{asset_name}_io_manager"] = self._translate_dataset(dataset, dataset_name)

        LOGGER.debug(f"Translated {len(named_io_managers)} IO manager(s)")
        return named_io_managers
