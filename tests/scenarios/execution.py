# mypy: ignore-errors

"""Helpers for tests that run a Kedro project through a Dagster definitions file.

`write_defs` writes a definitions file that Dagster can reconstruct in another
process, as the multiprocess executor and the backfill daemon do. Its hook recorder
writes one JSON line per Kedro hook call, with the process ID, so that the hooks of
every process can be read back with `hook_records` and `hook_names`.
`add_mlflow` adds kedro-mlflow, tracking to a SQLite database, to a project that the
scenario factory built. `tests/conftest.py` exposes `write_defs` and `add_mlflow`
as the fixtures `defs_writer` and `mlflow_tracking`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import dagster as dg
import yaml
from dagster._core.definitions.reconstruct import ReconstructableRepository

from .project_factory import KedroProjectOptions

# The definitions file is loaded by the test process and by every step process of the
# multiprocess executor. Hooks write one JSON line per call, with the process ID.
DEFS_TEMPLATE = """
import json
import os
from pathlib import Path

import dagster as dg
import kedro.framework.session.session as kedro_session
from kedro.framework.hooks import hook_impl

from kedro_dagster import KedroProjectTranslator, with_kedro_hooks

if {disable_plugins!r}:
    # Step processes do not get the plugin filter of the test session.
    kedro_session._register_hooks_entry_points = lambda *args, **kwargs: None

RECORD_FILE = {record_file!r}
RECORDED_RUN_PARAMS = {recorded_run_params!r}
RECORD_CONTEXT_HOOKS = {record_context_hooks!r}


class Recorder:
    def _record(self, hook, **fields):
        with open(RECORD_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({{"hook": hook, "pid": os.getpid(), **fields}}) + "\\n")

    @staticmethod
    def _run_params(run_params):
        return {{key: run_params[key] for key in RECORDED_RUN_PARAMS if key in run_params}}

    if RECORD_CONTEXT_HOOKS:

        @hook_impl
        def after_context_created(self, context):
            self._record("after_context_created")

        @hook_impl
        def after_catalog_created(self, catalog):
            self._record("after_catalog_created")

    @hook_impl
    def before_pipeline_run(self, run_params, pipeline, catalog):
        self._record(
            "before_pipeline_run",
            nodes=sorted(n.name for n in pipeline.nodes),
            **self._run_params(run_params),
        )

    @hook_impl
    def after_pipeline_run(self, run_params, run_result, pipeline, catalog):
        self._record("after_pipeline_run", run_result=run_result, **self._run_params(run_params))

    @hook_impl
    def on_pipeline_error(self, error, run_params, pipeline, catalog):
        self._record(
            "on_pipeline_error", error_type=type(error).__name__, error=str(error), **self._run_params(run_params)
        )

    @hook_impl
    def before_node_run(self, node):
        self._record("before_node_run", node=node.name)

    @hook_impl
    def after_node_run(self, node):
        self._record("after_node_run", node=node.name)

    @hook_impl
    def on_node_error(self, node):
        self._record("on_node_error", node=node.name)


translator = KedroProjectTranslator(project_path=Path({project_path!r}), env={env!r})
translator._context._hook_manager.register(Recorder())
location = translator.to_dagster()

{extra_assets}

defs = dg.Definitions(
    assets=list(location.named_assets.values()) + EXTRA_ASSETS,
    resources=location.named_resources | {{"io_manager": {io_manager}}},
    jobs=list(location.named_jobs.values()),
    executor={executor},
)
"""

# Run params that the pipeline hooks of the recorder write to the record file.
RECORDED_RUN_PARAMS = (
    "pipeline_name",
    "pipeline_names",
    "runner",
    "node_names",
    "partition_key",
    "partition_range_start",
    "partition_range_end",
    "dagster_run_id",
    "dagster_backfill_id",
)


def pipeline_entry(name: str) -> dict:
    """Return the pipeline name entry of the run params for the installed Kedro."""
    from kedro_dagster.utils import KEDRO_VERSION

    return {"pipeline_names": [name]} if KEDRO_VERSION >= (1, 2, 0) else {"pipeline_name": name}


DEFAULT_EXECUTOR = "with_kedro_hooks(dg.in_process_executor, location.kedro_runs)"

MLFLOW_SETTINGS = """

from kedro_mlflow.framework.hooks import MlflowHook

HOOKS = (MlflowHook(),)
"""

MLFLOW_EXPERIMENT = "kedro_dagster_regression"


def write_defs(
    project_path: Path,
    tmp_path: Path,
    executor: str = DEFAULT_EXECUTOR,
    disable_plugins: bool = True,
    env: str = "base",
    extra_assets: str = "EXTRA_ASSETS = []",
    defs_name: str = "kedro_dagster_test_defs",
    record_context_hooks: bool = False,
    io_manager: str = "dg.fs_io_manager",
) -> SimpleNamespace:
    """Write a reconstructable definitions file for a Kedro project.

    Parameters
    ----------
    project_path : Path
        Root of the Kedro project.
    tmp_path : Path
        Folder that receives the definitions file and the hook record file.
    executor : str
        Python expression of the `Definitions` executor. `location` names the
        translated code location.
    disable_plugins : bool
        Whether the step processes skip the hooks of installed Kedro plugins. A
        project that registers kedro-mlflow in its settings sets it to `False`.
    env : str
        Kedro environment of the translation.
    extra_assets : str
        Python code that defines `EXTRA_ASSETS`, a list of hand-written assets added
        to the `Definitions` next to the assets of the project.
    defs_name : str
        Module name of the definitions file. Two projects loaded in one process need
        two names.
    record_context_hooks : bool
        Whether the recorder also records `after_context_created` and
        `after_catalog_created`.
    io_manager : str
        Python expression of the `io_manager` resource of the `Definitions`.
        `extra_assets` can define the names it uses.

    Returns
    -------
    SimpleNamespace
        The project path, the environment, the definitions file, the record file and
        the `ReconstructableRepository` of the definitions.
    """
    record_file = tmp_path / "hooks.jsonl"
    defs_file = tmp_path / f"{defs_name}.py"
    defs_file.write_text(
        DEFS_TEMPLATE.format(
            disable_plugins=disable_plugins,
            record_file=str(record_file),
            recorded_run_params=RECORDED_RUN_PARAMS,
            project_path=str(project_path),
            env=env,
            executor=executor,
            extra_assets=extra_assets,
            record_context_hooks=record_context_hooks,
            io_manager=io_manager,
        ),
        encoding="utf-8",
    )
    return SimpleNamespace(
        project_path=project_path,
        env=env,
        defs_file=defs_file,
        record_file=record_file,
        repo=ReconstructableRepository.for_file(str(defs_file), "defs"),
    )


def load_defs(project: SimpleNamespace):
    """Load the definitions file and return its definitions and its `KedroRuns` object."""
    definitions = project.repo.get_definition()
    module = sys.modules[project.defs_file.stem]
    assert Path(module.__file__) == project.defs_file
    return definitions, module.location.kedro_runs


def hook_records(project: SimpleNamespace) -> list[dict]:
    """Return the hook calls recorded by every process, in the order of the record file."""
    if not project.record_file.exists():
        return []
    return [json.loads(line) for line in project.record_file.read_text(encoding="utf-8").splitlines()]


def hook_names(project: SimpleNamespace) -> list[str]:
    """Return the names of the recorded hook calls."""
    return [record["hook"] for record in hook_records(project)]


def execute_job(project: SimpleNamespace, job_name: str, instance, **kwargs):
    """Run a declared job of the definitions file with `dg.execute_job`, without raising."""
    return dg.execute_job(
        project.repo.get_reconstructable_job(f"{project.env}__{job_name}"),
        instance=instance,
        raise_on_error=False,
        **kwargs,
    )


def add_mlflow(options: KedroProjectOptions, tmp_path: Path) -> str:
    """Add kedro-mlflow, tracking to a SQLite database, to a built project.

    The project gets `conf/<env>/mlflow.yml` and registers the kedro-mlflow hook in
    its `settings.py`.

    Parameters
    ----------
    options : KedroProjectOptions
        Options of a project that the scenario factory built.
    tmp_path : Path
        Folder that receives the tracking database and the artifacts.

    Returns
    -------
    str
        The MLflow tracking URI of the project.
    """
    tracking_uri = f"sqlite:///{tmp_path / 'mlflow.db'}"
    mlflow_config = {
        "server": {"mlflow_tracking_uri": tracking_uri},
        "tracking": {
            "experiment": {
                "name": MLFLOW_EXPERIMENT,
                "create_experiment_kwargs": {"artifact_location": str(tmp_path / "mlartifacts")},
            }
        },
    }
    conf_dir = options.project_path / "conf" / options.env
    (conf_dir / "mlflow.yml").write_text(yaml.safe_dump(mlflow_config), encoding="utf-8")

    settings_file = options.project_path / "src" / options.package_name / "settings.py"
    settings_file.write_text(settings_file.read_text(encoding="utf-8") + MLFLOW_SETTINGS, encoding="utf-8")
    sys.modules.pop(f"{options.package_name}.settings", None)
    return tracking_uri


def mlflow_runs(tracking_uri: str) -> list:
    """Return the MLflow runs of the experiment that `add_mlflow` configures."""
    from mlflow.tracking import MlflowClient

    client = MlflowClient(tracking_uri=tracking_uri)
    experiment = client.get_experiment_by_name(MLFLOW_EXPERIMENT)
    if experiment is None:
        return []
    return client.search_runs([experiment.experiment_id])
