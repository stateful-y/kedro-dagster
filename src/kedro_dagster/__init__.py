"""Kedro plugin for running a project with Dagster."""

import logging as _logging

try:
    from kedro_dagster._version import __version__
except ModuleNotFoundError:
    __version__ = "0.0.0"

from .catalog import CatalogTranslator
from .dagster import ExecutorCreator, LoggerCreator, ScheduleCreator
from .datasets import NOTHING_OUTPUT, DagsterNothingDataset, DagsterPartitionedDataset
from .execution import KedroRuns, execute_in_process, materialize, with_kedro_hooks
from .kedro import KedroRunTranslator
from .logging import (
    DagsterColoredFormatter,
    DagsterJsonFormatter,
    DagsterRichFormatter,
    dagster_colored_formatter,
    dagster_json_formatter,
    dagster_rich_formatter,
    getLogger,
)
from .nodes import NodeTranslator
from .pipelines import PipelineTranslator
from .translator import DagsterCodeLocation, KedroProjectTranslator

_logging.getLogger(__name__).setLevel(_logging.INFO)


__all__ = [
    "CatalogTranslator",
    "NOTHING_OUTPUT",
    "DagsterNothingDataset",
    "DagsterPartitionedDataset",
    "ExecutorCreator",
    "LoggerCreator",
    "ScheduleCreator",
    "KedroRunTranslator",
    "NodeTranslator",
    "PipelineTranslator",
    "DagsterCodeLocation",
    "KedroProjectTranslator",
    "DagsterRichFormatter",
    "DagsterJsonFormatter",
    "DagsterColoredFormatter",
    "dagster_rich_formatter",
    "dagster_json_formatter",
    "dagster_colored_formatter",
    "getLogger",
    "with_kedro_hooks",
    "execute_in_process",
    "materialize",
    "KedroRuns",
]
