# mypy: ignore-errors

from __future__ import annotations

import ast
import importlib
import json
import subprocess
import sys
from importlib.resources import files
from pathlib import Path

import dagster as dg
import pytest
from dagster._core.definitions.reconstruct import ReconstructableRepository
from tests.scenarios.project_factory import KedroProjectOptions


def test_import_definitions_from_template_exec_filebacked_local(kedro_project_exec_filebacked_local, monkeypatch):
    """Import the `kedro_dagster.templates.definitions` template while inside a real
    Kedro project scenario and assert it exposes `default_executor` and `defs`.
    """

    project_opts = kedro_project_exec_filebacked_local
    project_path = project_opts.project_path

    # Ensure the template's runtime discovery picks up the test project
    monkeypatch.chdir(project_path)

    # Force re-import so the module executes in the context of the test project
    sys.modules.pop("kedro_dagster.templates.definitions", None)
    module = importlib.import_module("kedro_dagster.templates.definitions")

    assert hasattr(module, "default_executor"), "Template should define `default_executor`"
    assert hasattr(module, "defs"), "Template should define `defs` (Dagster Definitions)"

    assert isinstance(module.default_executor, dg.ExecutorDefinition)
    assert isinstance(module.defs, dg.Definitions)


def _has_translator_assignment(module: ast.Module) -> bool:
    for node in module.body:
        if isinstance(node, ast.Assign):
            # translator = ...
            if any(isinstance(t, ast.Name) and t.id == "translator" for t in node.targets):
                return True
    return False


def _calls_to_dagster(module: ast.Module) -> bool:
    for node in ast.walk(module):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "to_dagster":
                return True
    return False


def _builds_dg_definitions(module: ast.Module) -> bool:
    for node in ast.walk(module):
        if isinstance(node, ast.Call):
            func = node.func
            # dg.Definitions(...)
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                if func.value.id == "dg" and func.attr == "Definitions":
                    return True
            # Definitions(...) (fallback if imported differently)
            if isinstance(func, ast.Name) and func.id == "Definitions":
                return True
    return False


def _wraps_executor_with_kedro_hooks(module: ast.Module) -> bool:
    for node in ast.walk(module):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "Definitions":
            for keyword in node.keywords:
                value = keyword.value
                if (
                    keyword.arg == "executor"
                    and isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id == "with_kedro_hooks"
                    and len(value.args) == 2
                    and ast.unparse(value.args[1]) == "dagster_code_location.kedro_runs"
                ):
                    return True
    return False


def test_definitions_template_ast_structure():
    """AST of definitions.py includes translator var, to_dagster() call, and dg.Definitions build."""
    code = (files("kedro_dagster") / "templates" / "definitions.py").read_text(encoding="utf-8")
    tree = ast.parse(code)

    assert _has_translator_assignment(tree), "Template should assign a 'translator' variable"
    assert _calls_to_dagster(tree), "Template should call translator.to_dagster()"
    assert _builds_dg_definitions(tree), "Template should build a dg.Definitions from translator output"
    assert _wraps_executor_with_kedro_hooks(tree), (
        "Template should pass `executor=with_kedro_hooks(..., dagster_code_location.kedro_runs)`"
    )


def _template_text() -> str:
    return (files("kedro_dagster") / "templates" / "definitions.py").read_text(encoding="utf-8")


def test_definitions_template_sets_no_io_manager():
    """The template leaves in-memory datasets to the IO manager of kedro-dagster (design D15)."""
    assert "io_manager" not in _template_text()


# The test wraps the template, unchanged, between a prefix that skips the hooks of
# installed Kedro plugins in every process and a suffix that records the hooks.
TEMPLATE_PREFIX = """
import kedro.framework.session.session as kedro_session

kedro_session._register_hooks_entry_points = lambda *args, **kwargs: None
"""

TEMPLATE_SUFFIX = """

import json as _json
import os as _os

from kedro.framework.hooks import hook_impl as _hook_impl


class _Recorder:
    def _record(self, hook, **fields):
        with open({record_file!r}, "a", encoding="utf-8") as f:
            f.write(_json.dumps({{"hook": hook, "pid": _os.getpid(), **fields}}) + "\\n")

    @_hook_impl
    def before_pipeline_run(self, run_params):
        self._record("before_pipeline_run")

    @_hook_impl
    def after_pipeline_run(self, run_params):
        self._record("after_pipeline_run")

    @_hook_impl
    def after_node_run(self, node):
        self._record("after_node_run", node=node.name)


translator._context._hook_manager.register(_Recorder())
"""


def _write_template(tmp_path: Path, name: str) -> tuple[Path, Path]:
    record_file = tmp_path / "hooks.jsonl"
    defs_file = tmp_path / f"{name}.py"
    defs_file.write_text(
        TEMPLATE_PREFIX + _template_text() + TEMPLATE_SUFFIX.format(record_file=str(record_file)), encoding="utf-8"
    )
    return defs_file, record_file


@pytest.mark.integration
def test_template_validates_on_the_quickstart_scenario(kedro_project_spaceflights_quickstart_local, tmp_path):
    """Task 9.8: `dagster definitions validate` loads the template in the quickstart project."""
    defs_file, _ = _write_template(tmp_path, "template_defs_quickstart")

    result = subprocess.run(
        [str(Path(sys.executable).parent / "dagster"), "definitions", "validate", "-f", str(defs_file)],
        cwd=kedro_project_spaceflights_quickstart_local.project_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr


CHAIN_REGISTRY = """
import pandas as pd
from kedro.pipeline import Pipeline, node


def make(value):
    return pd.DataFrame({"value": [value]})


def double(frame):
    return frame.assign(value=frame["value"] * 2)


def register_pipelines():
    return {
        "__default__": Pipeline([
            node(make, "params:value", "made", name="make"),
            node(double, "made", "doubled", name="double"),
        ])
    }
"""


@pytest.mark.integration
def test_template_executor_runs_a_job_with_no_executor(project_scenario_factory, tmp_path, instance, monkeypatch):
    """Task 9.8: the template's wrapped multiprocess executor fires the pipeline hooks of a job
    with no executor in `dagster.yml`, and passes an in-memory value between its two nodes.
    """
    options = project_scenario_factory(
        KedroProjectOptions(
            env="local",
            catalog={"doubled": {"type": "pandas.CSVDataset", "filepath": "data/doubled.csv"}},
            dagster={"jobs": {"chain": {"pipeline": {"pipeline_name": "__default__"}}}},
            parameters={"value": 21},
            pipeline_registry_py=CHAIN_REGISTRY,
        ),
        project_name="template-executor",
    )
    monkeypatch.chdir(options.project_path)
    defs_file, record_file = _write_template(tmp_path, "template_defs_chain")
    repo = ReconstructableRepository.for_file(str(defs_file), "defs")

    result = dg.execute_job(repo.get_reconstructable_job("local__chain"), instance=instance, raise_on_error=False)

    assert result.success
    records = [json.loads(line) for line in record_file.read_text(encoding="utf-8").splitlines()]
    assert [record["hook"] for record in records if "pipeline" in record["hook"]] == [
        "before_pipeline_run",
        "after_pipeline_run",
    ]
    node_pids = {record["pid"] for record in records if record["hook"] == "after_node_run"}
    pipeline_pids = {record["pid"] for record in records if "pipeline" in record["hook"]}
    assert len(node_pids) == 2
    assert not node_pids & pipeline_pids
    assert (options.project_path / "data" / "doubled.csv").read_text(encoding="utf-8").split() == ["value", "42"]
