"""Shared constants for the Kedro-Dagster plugin."""

import re

KEDRO_DAGSTER_SEPARATOR = "__"
"""Separator used to convert dotted Kedro dataset names into Dagster-safe identifiers."""

DAGSTER_GROUP_SEPARATOR = "/"
"""Separator for hierarchical Dagster asset group names (supported since Dagster 1.13.9)."""

DAGSTER_ALLOWED_PATTERN = re.compile(r"^[A-Za-z0-9_]+$")
"""Regex that matches valid Dagster asset/resource names."""

NOTHING_OUTPUT = "__nothing__"
"""Sentinel value returned by :class:`~kedro_dagster.datasets.DagsterNothingDataset`."""

RANGE_TAG = "kedro_dagster.range"
"""Kedro node tag with which a keyed node opts in to range runs: one run that covers several keys."""

DEFAULT_PARTITION_PARAMS = ("partition_key", "partition_start", "partition_end")
"""Default names of the key, start and end partition parameters, which ``partition_params`` in ``dagster.yml`` can rename."""

DEFAULT_MAX_KEYS_PER_RUN = 31
"""Maximum number of keys of a range run for a node that ``range_runs`` in ``dagster.yml`` gives no value."""
