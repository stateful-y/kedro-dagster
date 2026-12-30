"""Utility functions."""

import hashlib
import importlib
import re
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path
from typing import TYPE_CHECKING, Any

import dagster as dg
from jinja2 import Environment, FileSystemLoader
from kedro.io import DatasetNotFoundError
from pydantic import create_model

from kedro_dagster.constants import DAGSTER_ALLOWED_PATTERN, DAGSTER_GROUP_SEPARATOR, KEDRO_DAGSTER_SEPARATOR
from kedro_dagster.datasets import DagsterNothingDataset

try:
    from dagster_mlflow import mlflow_tracking
except ImportError:
    mlflow_tracking = None

if TYPE_CHECKING:
    from kedro.io import CatalogProtocol
    from kedro.io.catalog_config_resolver import CatalogConfigResolver
    from kedro.pipeline import Pipeline
    from kedro.pipeline.node import Node
    from pydantic import BaseModel

LOGGER = getLogger(__name__)


def _get_version(package: str) -> tuple[int, int, int]:
    """Return a package version as a tuple: (major, minor, patch).

    Falls back to (0, 0, 0) when the package cannot be imported or the
    version string cannot be parsed. This avoids importing heavy internals
    and relies on the ``__version__`` attribute being present on the
    top-level package across versions.
    """
    try:
        module = importlib.import_module(package)
    except Exception:  # pragma: no cover
        return 0, 0, 0

    version_str = str(getattr(module, "__version__", "0.0.0"))
    # Most libraries (including Kedro and Dagster) use SemVer: X.Y.Z[...]
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)", version_str)
    if m:
        return int(m.group(1)), int(m.group(2)), int(m.group(3))

    return 0, 0, 0  # pragma: no cover


# Compute and expose module-level constants for importers.
KEDRO_VERSION = _get_version("kedro")
DAGSTER_VERSION = _get_version("dagster")

SUPPORTS_HIERARCHICAL_GROUPS = DAGSTER_VERSION >= (1, 13, 9)
"""Whether the installed Dagster renders ``/``-separated hierarchical asset groups (>= 1.13.9).

When ``True``, namespace segments are joined with :data:`~kedro_dagster.constants.DAGSTER_GROUP_SEPARATOR`
(``/``) to form nested groups; otherwise they fall back to
:data:`~kedro_dagster.constants.KEDRO_DAGSTER_SEPARATOR` (``__``).
"""


@dataclass
class CliContext:
    """Runtime context passed to CLI command handlers.

    Parameters
    ----------
    env : str
        Kedro environment name.
    metadata : Any
        Kedro ``ProjectMetadata`` instance.
    """

    env: str
    metadata: Any


def find_kedro_project(current_dir: Path) -> Path | None:
    """Locate the Kedro project root starting from ``current_dir``.

    This wraps Kedro's ``_find_kedro_project`` with a version-compatible
    import that works across Kedro releases where the function moved modules.

    Parameters
    ----------
    current_dir : Path
        Directory to start searching from.

    Returns
    -------
    Path or None
        Project root path if found, else ``None``.

    See Also
    --------
    `kedro_dagster.translator.KedroProjectTranslator` :
        Uses this to auto-discover the project root.
    """
    # Use the module-level constant to avoid repeated imports/parsing.
    from kedro.utils import find_kedro_project as _find_kedro_project

    return _find_kedro_project(current_dir)  # type: ignore[no-any-return]


def render_jinja_template(src: str | Path, is_cookiecutter: bool = False, **kwargs: Any) -> str:
    """Render a Jinja template from a file or string.

    Parameters
    ----------
    src : str or Path
        Path to the template file or template string.
    is_cookiecutter : bool, optional
        Whether to use cookiecutter-style rendering.
    **kwargs
        Variables to pass to the template.

    Returns
    -------
    str
        Rendered template as a string.

    See Also
    --------
    `kedro_dagster.utils.write_jinja_template` :
        Renders and writes a template to disk in one step.
    """
    # Resolve to an absolute filesystem path to avoid platform-specific quirks
    # with drive-less absolute paths on Windows (e.g., "/tmp").
    src = Path(src).resolve()

    template_loader = FileSystemLoader(searchpath=str(src.parent))
    # the keep_trailing_new_line option is mandatory to
    # make sure that black formatting will be preserved
    # autoescape stays off: this renders code/config file templates, not HTML,
    # so HTML-escaping would corrupt the generated output.
    template_env = Environment(loader=template_loader, keep_trailing_newline=True)  # noqa: S701
    template = template_env.get_template(src.name)
    if is_cookiecutter:
        # we need to match tags from a cookiecutter object
        # but cookiecutter only deals with folder, not file
        # thus we need to create an object with all necessary attributes
        class FalseCookieCutter:
            def __init__(self, **kwargs: Any):
                self.__dict__.update(kwargs)

        parsed_template = template.render(cookiecutter=FalseCookieCutter(**kwargs))
    else:
        parsed_template = template.render(**kwargs)

    return parsed_template  # type: ignore[no-any-return]


def write_jinja_template(src: str | Path, dst: str | Path, **kwargs: Any) -> None:
    """Render and write a Jinja template to a destination file.

    Parameters
    ----------
    src : str or Path
        Path to the template file.
    dst : str or Path
        Path to the output file.
    **kwargs
        Variables to pass to the template.

    See Also
    --------
    `kedro_dagster.utils.render_jinja_template` :
        Renders a template without writing to disk.
    """
    dst = Path(dst)
    parsed_template = render_jinja_template(src, **kwargs)
    with open(dst, "w") as file_handler:
        file_handler.write(parsed_template)


def get_asset_key_from_dataset_name(dataset_name: str, env: str) -> dg.AssetKey:
    """Get a Dagster AssetKey from a Kedro dataset name and environment.

    Parameters
    ----------
    dataset_name : str
        Kedro dataset name.
    env : str
        Kedro environment.

    Returns
    -------
    AssetKey
        Corresponding Dagster AssetKey.
    """
    return dg.AssetKey([env] + dataset_name.split("."))


def is_nothing_asset_name(catalog: "CatalogProtocol", dataset_name: str) -> bool:
    """Return True if the catalog entry is a DagsterNothingDataset.

    Parameters
    ----------
    catalog : CatalogProtocol
        Kedro DataCatalog or mapping-like object.
    dataset_name : str
        Kedro dataset name.

    Returns
    -------
    bool
        ``True`` if the dataset is a ``DagsterNothingDataset``.

    See Also
    --------
    `kedro_dagster.datasets.DagsterNothingDataset` :
        Sentinel dataset type for Dagster Nothing assets.
    """
    dataset = get_dataset_from_catalog(catalog, dataset_name)
    return isinstance(dataset, DagsterNothingDataset)


def get_dataset_from_catalog(catalog: "CatalogProtocol", dataset_name: str) -> Any | None:
    """Return a dataset of a Kedro catalog, or ``None`` when the catalog has no entry for it.

    An entry that exists and cannot be built is not absent: its error is raised, on every
    lookup.

    Parameters
    ----------
    catalog : CatalogProtocol
        Kedro catalog or mapping-like object.
    dataset_name : str
        Name of the dataset to retrieve.

    Returns
    -------
    Any or None
        Dataset instance if found, else ``None``.

    Raises
    ------
    DatasetError
        If the catalog has an entry for the dataset and Kedro cannot build it, for example
        because of an unknown class or argument.

    See Also
    --------
    `kedro_dagster.utils.is_nothing_asset_name` :
        Uses this to check for sentinel Nothing datasets.
    `kedro_dagster.catalog.CatalogTranslator` :
        Translates catalog datasets into Dagster IO managers.
    """
    # Kedro removes an entry from this private dictionary before it builds the dataset.
    lazy_datasets = getattr(catalog, "_lazy_datasets", {})
    lazy_dataset = lazy_datasets.get(dataset_name)
    result = None
    try:
        result = catalog.get(dataset_name)
    except DatasetNotFoundError:
        pass
    except Exception:
        if lazy_dataset is not None:
            # Without the entry, the next lookup would report the dataset as absent.
            lazy_datasets[dataset_name] = lazy_dataset
        raise

    if result is None:
        LOGGER.info(f"Dataset '{dataset_name}' not found in catalog.")

    return result


def get_match_pattern_from_catalog_resolver(config_resolver: "CatalogConfigResolver", ds_name: str) -> Any:
    """Return the matching dataset pattern from a CatalogConfigResolver.

    Kedro 1.x exposes ``match_dataset_pattern`` while older Kedro versions
    exposed ``match_pattern``. This helper abstracts over that difference and
    returns the first matching pattern string or ``None`` when no match is
    found or when the API is unavailable.

    Parameters
    ----------
    config_resolver : CatalogConfigResolver
        An instance of Kedro's CatalogConfigResolver.
    ds_name : str
        Dataset name to match against resolver patterns.

    Returns
    -------
    str or None
        The first matching pattern or ``None``.

    See Also
    --------
    `kedro_dagster.utils.get_partition_mapping` :
        Uses pattern matching to resolve partition mappings.
    """
    # Try both method names regardless of Kedro version, preferring the newer name
    for method_name in ("match_dataset_pattern", "match_pattern"):
        match_method = getattr(config_resolver, method_name, None)
        if callable(match_method):  # pragma: no cover
            try:
                return match_method(ds_name)
            except Exception:
                LOGGER.debug(f"Resolver.{method_name} failed for dataset '{ds_name}'", exc_info=True)
    return None


def get_partition_mapping(
    partition_mappings: dict[str, dg.PartitionMapping] | None,
    downstream_dataset_names: list[str],
    config_resolver: "CatalogConfigResolver",
) -> dg.PartitionMapping | None:
    """Return the mapping that an upstream dataset declares for a read by a downstream dataset.

    Each downstream dataset name is looked up as written, in its Dagster form (dots replaced
    by `__`), and through the catalog pattern it matches. The first name that has a mapping
    gives the result.

    Parameters
    ----------
    partition_mappings : dict[str, PartitionMapping] or None
        Mappings of the upstream dataset, keyed by downstream dataset name or pattern, or
        `None` when it declares none.
    downstream_dataset_names : list[str]
        Names of the datasets that the reading node writes.
    config_resolver : CatalogConfigResolver
        Catalog config resolver to match patterns.

    Returns
    -------
    PartitionMapping or None
        Declared mapping, or `None` when the upstream dataset declares none for these
        datasets. The caller then applies the default mapping.

    See Also
    --------
    `kedro_dagster.utils.get_match_pattern_from_catalog_resolver` :
        Resolves dataset patterns for mapping lookups.
    `kedro_dagster.datasets.partitioned_dataset.DagsterPartitionedDataset` :
        Defines partition mappings consumed here.
    """
    if not partition_mappings:
        return None
    for downstream_dataset_name in downstream_dataset_names:
        candidates = (
            downstream_dataset_name,
            format_dataset_name(downstream_dataset_name),
            get_match_pattern_from_catalog_resolver(config_resolver, downstream_dataset_name),
        )
        for candidate in candidates:
            if candidate is not None and candidate in partition_mappings:
                return partition_mappings[candidate]
    return None


def format_dataset_name(name: str) -> str:
    """Convert a dataset name so that it is valid under Dagster's naming convention.

    Parameters
    ----------
    name : str
        Name to format.

    Returns
    -------
    str
        Formatted name.

    See Also
    --------
    `kedro_dagster.utils.unformat_asset_name` :
        Inverse operation converting Dagster names back to Kedro names.
    `kedro_dagster.utils.format_node_name` :
        Analogous formatter for Kedro node names.
    """
    # Special-case Dagster reserved identifiers to avoid conflicts with op/asset arg names
    # See dagster._core.definitions.utils.DISALLOWED_NAMES which includes "input" and "output".
    if name in {"input", "output"}:
        msg = f"Dataset name `{name}` is reserved in Dagster. Please rename your Kedro dataset to avoid conflicts with Dagster's naming convention."
        LOGGER.error(msg)
        raise ValueError(msg)

    dataset_name = name.replace(".", KEDRO_DAGSTER_SEPARATOR)

    if not DAGSTER_ALLOWED_PATTERN.match(dataset_name):
        dataset_name = re.sub(r"[^A-Za-z0-9_]", KEDRO_DAGSTER_SEPARATOR, dataset_name)
        LOGGER.warning(
            f"Dataset name `{name}` is not valid under Dagster's naming convention. "
            "Prefer naming your Kedro datasets with valid Dagster names. "
            f"Dataset named `{name}` has been converted to `{dataset_name}`."
        )

    return dataset_name


def format_node_name(name: str) -> str:
    """Convert a node name so that it is valid under Dagster's naming convention.

    Parameters
    ----------
    name : str
        Node name to format.

    Returns
    -------
    str
        Formatted name.

    See Also
    --------
    `kedro_dagster.utils.format_dataset_name` :
        Analogous formatter for Kedro dataset names.
    `kedro_dagster.nodes.NodeTranslator.create_op` :
        Uses formatted node names for Dagster op definitions.
    """
    dagster_name = name.replace(".", KEDRO_DAGSTER_SEPARATOR)

    if not DAGSTER_ALLOWED_PATTERN.match(dagster_name):
        dagster_name = f"unnamed_node_{hashlib.md5(name.encode('utf-8'), usedforsecurity=False).hexdigest()}"
        LOGGER.warning(
            "Node is either unnamed or not in regex ^[A-Za-z0-9_]+$. "
            "Prefer naming your Kedro nodes directly using a `name`. "
            f"Node named `{name}` has been converted to `{dagster_name}`."
        )

    return dagster_name


def unformat_asset_name(name: str) -> str:
    """Convert a Dagster-formatted asset name back to Kedro's naming convention.

    Parameters
    ----------
    name : str
        Dagster-formatted name.

    Returns
    -------
    str
        Original Kedro name.

    See Also
    --------
    `kedro_dagster.utils.format_dataset_name` :
        Inverse operation converting Kedro names to Dagster names.
    """

    return name.replace(KEDRO_DAGSTER_SEPARATOR, ".")


def _create_pydantic_model_from_dict(
    name: str, params: dict[str, Any], __base__: Any, __config__: Any = None
) -> "BaseModel":
    """Dynamically create a Pydantic model from a dictionary of parameters.

    Parameters
    ----------
    name : str
        Name of the model.
    params : dict[str, Any]
        Parameters for the model.
    __base__ : Any
        Base class for the model.
    __config__ : Any, optional
        Optional Pydantic config.

    Returns
    -------
    BaseModel
        Created Pydantic model.

    See Also
    --------
    `kedro_dagster.nodes.NodeTranslator._get_node_parameters_config` :
        Uses this to create parameter config models.
    """
    fields = {}
    for param_name, param_value in params.items():
        if isinstance(param_value, dict):
            # Recursively create a nested model for nested dictionaries
            nested_model = _create_pydantic_model_from_dict(name, param_value, __base__=__base__, __config__=__config__)
            # Provide a default instance so the field is not required at construction time
            try:
                default_nested = nested_model()
            except Exception:
                # Fallback to raw dict if instantiation fails for any reason
                default_nested = param_value
                nested_model = dict
            fields[param_name] = (nested_model, default_nested)
        else:
            # Use the type of the value as the field type
            param_type = type(param_value)
            if param_type is type(None):
                param_type = dg.Any

            fields[param_name] = (param_type, param_value)

    # In Pydantic v2, when both a base class and config are provided, we must
    # pass __config__ through to create_model so that it is merged/applied to
    # the resulting model.
    if __base__ is None:
        model = create_model(name, __config__=__config__, **fields)
    else:
        model = create_model(name, __base__=__base__, __config__=__config__, **fields)

    return model


def is_mlflow_enabled() -> bool:
    """Check if MLflow is enabled in the Kedro context.

    Returns
    -------
    bool
        ``True`` if MLflow is enabled, ``False`` otherwise.

    See Also
    --------
    `kedro_dagster.utils.get_mlflow_resource_from_config` :
        Creates a Dagster resource when MLflow is enabled.
    `kedro_dagster.utils.get_mlflow_run_url` :
        Returns the MLflow UI URL for the active run.
    """
    try:
        import kedro_mlflow  # NOQA
        import mlflow  # NOQA

        return True
    except ImportError:
        return False


def _is_param_name(dataset_name: str) -> bool:
    """Determine if a dataset name should be treated as a parameter.

    Parameters
    ----------
    dataset_name : str
        Dataset name.

    Returns
    -------
    bool
        ``True`` if the name is a parameter, ``False`` otherwise.

    See Also
    --------
    `kedro_dagster.utils.is_nothing_asset_name` :
        Checks if a dataset is a Nothing sentinel.
    """
    return dataset_name.startswith("params:") or dataset_name == "parameters"


def _sanitize_group_segment(segment: str) -> str:
    """Make a single asset-group path segment valid under Dagster's naming rules.

    Each segment of a group name must match ``[A-Za-z0-9_]+``; any other
    character (including a stray ``.``) is replaced with
    :data:`~kedro_dagster.constants.KEDRO_DAGSTER_SEPARATOR` (``__``), mirroring
    :func:`format_node_name`.

    Parameters
    ----------
    segment : str
        A single group path segment.

    Returns
    -------
    str
        Sanitized segment.
    """
    return re.sub(r"[^A-Za-z0-9_]", KEDRO_DAGSTER_SEPARATOR, segment)


def _normalize_group_name(segments: list[str]) -> str:
    """Join namespace segments into a Dagster asset group name.

    Each segment is sanitized to ``[A-Za-z0-9_]`` and empty segments are
    dropped. Segments are joined with ``/`` when the installed Dagster supports
    hierarchical group names (>= 1.13.9, see :data:`SUPPORTS_HIERARCHICAL_GROUPS`)
    and with ``__`` otherwise.

    Parameters
    ----------
    segments : list[str]
        Ordered group path segments (e.g. ``["marketing", "ads"]``).

    Returns
    -------
    str
        A valid Dagster group name (e.g. ``"marketing/ads"`` or ``"marketing__ads"``).
    """
    separator = DAGSTER_GROUP_SEPARATOR if SUPPORTS_HIERARCHICAL_GROUPS else KEDRO_DAGSTER_SEPARATOR
    return separator.join(_sanitize_group_segment(segment) for segment in segments if segment)


def _normalize_group_override(raw_group_name: str) -> str:
    """Normalize a catalog ``metadata['group_name']`` override into a valid group name.

    The override is split on ``/`` (the user's hierarchy marker) and re-joined
    with the version-appropriate separator. If it uses ``/`` on a Dagster that
    does not support hierarchical groups, it degrades to ``__`` with a warning
    rather than raising ``DagsterInvalidDefinitionError``.

    Parameters
    ----------
    raw_group_name : str
        Raw override string from the catalog metadata.

    Returns
    -------
    str
        Normalized group name.
    """
    segments = raw_group_name.split(DAGSTER_GROUP_SEPARATOR)
    if len(segments) > 1 and not SUPPORTS_HIERARCHICAL_GROUPS:
        LOGGER.warning(
            f"Asset group override `{raw_group_name}` uses hierarchical `/` separators, which require "
            f"Dagster >= 1.13.9. Falling back to a `{KEDRO_DAGSTER_SEPARATOR}`-separated group name."
        )
    return _normalize_group_name(segments)


def _get_node_group_name(node: "Node") -> str:
    """Return the Dagster asset group name for a Kedro node.

    The group is derived from the node's Kedro **namespace** (the dotted prefix
    of its name), rendered hierarchically (``marketing.ads`` -> ``marketing/ads``)
    when Dagster supports it. A node without a namespace falls back to the name of
    the pipeline it belongs to. Pipeline membership itself is expressed by the
    Dagster job, so the pipeline name is not folded into a namespaced node's group.

    Parameters
    ----------
    node : Node
        Kedro node.

    Returns
    -------
    str
        Asset group name for the node's outputs.

    See Also
    --------
    `kedro_dagster.utils._normalize_group_name` :
        Joins namespace segments with the version-appropriate separator.
    `kedro_dagster.nodes.NodeTranslator` :
        Uses group names when building Dagster assets.
    """
    from kedro.framework.project import find_pipelines

    try:
        pipelines: dict[str, Pipeline] = find_pipelines()
    except Exception:
        LOGGER.warning(
            f"Node `{node.name}` could not be matched to a pipeline. Assigning '__none__' as its asset group name."
        )
        return "__none__"

    for pipeline_name, pipeline in pipelines.items():
        if pipeline_name != "__default__":
            for pipeline_node in pipeline.nodes:
                if node.name == pipeline_node.name:
                    if "." in node.name:
                        # Namespaced node: group by the namespace hierarchy, not the pipeline.
                        return _normalize_group_name(node.name.split(".")[:-1])
                    return pipeline_name

    LOGGER.warning(f"Node `{node.name}` is not part of any pipelines. Assigning '__none__' as its asset group name.")

    return "__none__"


def get_filter_params_dict(pipeline_config: dict[str, Any]) -> dict[str, Any]:
    """Extract filter parameters from a pipeline config dict.

    Parameters
    ----------
    pipeline_config : dict[str, Any]
        Pipeline configuration.

    Returns
    -------
    dict[str, Any]
        Filter parameters.

    See Also
    --------
    `kedro_dagster.config.PipelineOptions` :
        Model whose fields are extracted by this function.
    `kedro_dagster.translator.KedroProjectTranslator.get_defined_pipelines` :
        Uses filter params to select and filter pipelines.
    """
    filter_params: dict[str, Any] = {
        "tags": pipeline_config.get("tags"),
        "from_nodes": pipeline_config.get("from_nodes"),
        "to_nodes": pipeline_config.get("to_nodes"),
        "node_names": pipeline_config.get("node_names"),
        "from_inputs": pipeline_config.get("from_inputs"),
        "to_outputs": pipeline_config.get("to_outputs"),
        "node_namespaces": pipeline_config.get("node_namespaces"),
    }

    return filter_params


def get_mlflow_resource_from_config(mlflow_config: "BaseModel") -> dg.ResourceDefinition:
    """Create a Dagster resource definition from MLflow config.

    Parameters
    ----------
    mlflow_config : BaseModel
        MLflow configuration.

    Returns
    -------
    ResourceDefinition
        Dagster resource definition for MLflow.

    See Also
    --------
    `kedro_dagster.utils.is_mlflow_enabled` :
        Checks whether MLflow integration is available.
    `kedro_dagster.utils.get_mlflow_run_url` :
        Returns the MLflow UI URL for the active run.
    """
    if mlflow_tracking is None:  # pragma: no cover
        msg = "dagster-mlflow is not installed. Please install it to use MLflow integration."
        LOGGER.error(msg)
        raise ImportError(msg)

    mlflow_resource = mlflow_tracking.configured({
        "experiment_name": mlflow_config.tracking.experiment.name,
        "mlflow_tracking_uri": mlflow_config.server.mlflow_tracking_uri,
        "parent_run_id": None,
    })

    return mlflow_resource


_LOCAL_MLFLOW_STORE_SCHEMES = frozenset({"file", "sqlite", "postgresql", "mysql", "mssql"})


def _remove_url_credentials(url: str) -> str:
    """Return a URL without its user name, password and query string.

    The URL of a tracking server or of a database can hold credentials before the
    host, or in the query string. In a database URL, the password can hold the
    characters ``/``, ``?`` and ``#`` as SQLAlchemy reads it, and the query string
    ends with the URL.
    """
    if "://" not in url:
        return url
    if url.lower().startswith(("http://", "https://")):
        url = re.sub(r"^([^:/?#]+://)[^/?#]*@", r"\1", url)
        return re.sub(r"\?[^#]*", "", url, count=1)
    url = re.sub(r"^([^:/?#]+://)(?:[^/?#]*|[^:/]*:[^@]*)@", r"\1", url)
    return url.split("?", 1)[0]


def get_mlflow_run_url(mlflow_config: "BaseModel") -> str:
    """Return a fully functional MLflow UI URL for the currently active run.

    Parameters
    ----------
    mlflow_config : BaseModel
        MLflow configuration.

    Returns
    -------
    str
        URL to the MLflow UI for the active run.

    See Also
    --------
    `kedro_dagster.utils.is_mlflow_enabled` :
        Checks whether MLflow integration is available.
    `kedro_dagster.utils.get_mlflow_resource_from_config` :
        Creates the Dagster resource for MLflow.
    """
    import mlflow

    run = mlflow.active_run()
    if run is None:
        raise RuntimeError("No active MLflow run.")

    exp_id = run.info.experiment_id
    run_id = run.info.run_id
    tracking_uri = mlflow.get_tracking_uri()

    # Remote tracking server
    if tracking_uri.startswith(("http://", "https://")):
        base = tracking_uri.rstrip("/")
        return f"{base}/#/experiments/{exp_id}/runs/{run_id}"

    # File or database backend (MLflow 3 recommends e.g. sqlite:///mlflow.db over
    # ./mlruns): no UI is served from the URI, so it must be configured separately
    scheme = tracking_uri.split("://", 1)[0].split("+", 1)[0]
    if scheme in _LOCAL_MLFLOW_STORE_SCHEMES:
        host = mlflow_config.ui.host
        port = mlflow_config.ui.port
        base = f"http://{host}:{port}"
        return f"{base}/#/experiments/{exp_id}/runs/{run_id}"

    raise ValueError(f"Unsupported MLflow tracking URI: {_remove_url_credentials(tracking_uri)}")


def get_mlflow_run_metadata(mlflow_config: "BaseModel | None") -> dict[str, str] | None:
    """Return the metadata of the active MLflow run, to attach to Dagster events.

    The two URLs hold no credentials: the user name, the password and the query
    string of the tracking URI are removed.

    Parameters
    ----------
    mlflow_config : BaseModel or None
        kedro-mlflow configuration of the Kedro context, `None` when MLflow is not configured.

    Returns
    -------
    dict[str, str] or None
        Experiment id, run id, tracking URI and run URL of the active run, or `None` when
        MLflow is not configured or no run is active.

    See Also
    --------
    `kedro_dagster.utils.get_mlflow_run_url` :
        Builds the run URL.
    """
    if mlflow_config is None:
        return None
    try:
        import mlflow
    except ImportError:
        return None

    run = mlflow.active_run()
    if run is None:
        return None
    return {
        "mlflow_experiment_id": run.info.experiment_id,
        "mlflow_run_id": run.info.run_id,
        "mlflow_tracking_uri": _remove_url_credentials(mlflow.get_tracking_uri()),
        "mlflow_run_url": _remove_url_credentials(get_mlflow_run_url(mlflow_config)),
    }


def _get_op_outputs(res: Any) -> dict[str, Any]:
    """Map output names to the output handles returned by an op invocation in a graph.

    Parameters
    ----------
    res : Any
        Value returned by the op invocation: ``None`` for an op without
        outputs, one output handle, or a tuple of output handles.

    Returns
    -------
    dict[str, Any]
        Output handles keyed by output name.
    """
    if res is None:
        return {}
    if hasattr(res, "output_name"):
        # Single output
        return {res.output_name: res}
    return {out_handle.output_name: out_handle for out_handle in res}


def describe_partitions_definition(partitions_def: dg.PartitionsDefinition | None) -> str:
    """Return a short text that names a partition definition in an error message.

    Parameters
    ----------
    partitions_def : PartitionsDefinition or None
        Partition definition, or `None` for the no-key group.

    Returns
    -------
    str
        Description of the definition.
    """
    if partitions_def is None:
        return "no key"
    if isinstance(partitions_def, dg.DynamicPartitionsDefinition):
        return f"dynamic '{partitions_def.name}'"
    if isinstance(partitions_def, dg.StaticPartitionsDefinition):
        return f"static {str(partitions_def)}"
    return str(partitions_def).rstrip(".")
