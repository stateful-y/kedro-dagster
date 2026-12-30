# mypy: ignore-errors

"""Tests for the Kedro pipeline hooks fired by `kedro_dagster.execution`."""

from __future__ import annotations

import inspect
import os
from types import SimpleNamespace

import dagster as dg
import pytest
from dagster._core.execution.retries import RetryMode

import kedro_dagster
from kedro_dagster.execution import (
    PIPELINE_HOOKS_NOT_RUN_MESSAGE,
    PIPELINE_HOOKS_TAG,
    KedroJob,
    KedroRuns,
    _error_info_to_exception,
    _KedroPipelineHooksExecutor,
    check_pipeline_hooks_ran,
    execute_in_process,
    with_kedro_hooks,
)

from .scenarios.execution import (
    execute_job,
    hook_names,
    hook_records,
    load_defs,
    mlflow_runs,
    pipeline_entry,
    write_defs,
)
from .scenarios.project_factory import KedroProjectOptions

PIPELINE_REGISTRY = """
from kedro.pipeline import Pipeline, node


def double(x):
    return 2 * x


def fail(x):
    raise ValueError("node failed on purpose")


def register_pipelines():
    ok = Pipeline([
        node(double, "params:value", "a", name="double"),
        node(double, "a", "b", name="double_again"),
    ])
    failing = Pipeline([
        node(double, "params:value", "c", name="double_c"),
        node(fail, "c", "d", name="fail"),
    ])
    return {"__default__": ok + failing, "ok": ok, "failing": failing}
"""

DAGSTER_CONFIG = {
    "executors": {
        "seq": {"in_process": {}},
        "multi": {"multiprocess": {"max_concurrent": 2}},
    },
    "jobs": {
        "ok": {"pipeline": {"pipeline_name": "ok"}, "executor": "seq"},
        "failing": {"pipeline": {"pipeline_name": "failing"}, "executor": "seq"},
        "ok_multi": {"pipeline": {"pipeline_name": "ok"}, "executor": "multi"},
        "failing_multi": {"pipeline": {"pipeline_name": "failing"}, "executor": "multi"},
        # No executor: the job uses the executor passed to `dg.Definitions`.
        "ok_default": {"pipeline": {"pipeline_name": "ok"}},
    },
}


@pytest.fixture
def hooks_project(project_scenario_factory, defs_writer):
    """Kedro project with a passing and a failing pipeline, and its definitions file."""
    options = project_scenario_factory(
        KedroProjectOptions(
            env="base",
            dagster=DAGSTER_CONFIG,
            parameters={"value": 1},
            pipeline_registry_py=PIPELINE_REGISTRY,
        ),
        project_name="kedro-project-execution",
    )
    return defs_writer(options.project_path)


class TestExecutorWrapper:
    """Pipeline hooks fired by an executor wrapped with `with_kedro_hooks`."""

    @pytest.mark.parametrize("job_name", ["ok", "ok_default"])
    def test_hooks_fire_once_in_order_with_in_process_executor(self, hooks_project, instance, job_name):
        """`before_pipeline_run` fires before the nodes and `after_pipeline_run` after them, once each."""
        result = execute_job(hooks_project, job_name, instance)

        assert result.success
        assert hook_names(hooks_project) == [
            "before_pipeline_run",
            "before_node_run",
            "after_node_run",
            "before_node_run",
            "after_node_run",
            "after_pipeline_run",
        ]
        records = hook_records(hooks_project)
        assert records[0].items() >= pipeline_entry("ok").items()
        assert records[0]["nodes"] == ["double", "double_again"]
        assert records[0]["dagster_run_id"] == result.run_id
        assert records[-1]["run_result"] == {}
        # The pipeline hooks fire in the run worker: here, the test process.
        assert {record["pid"] for record in records} == {os.getpid()}

        dagster_run = instance.get_run_by_id(result.run_id)
        assert dagster_run.tags[PIPELINE_HOOKS_TAG] == "true"

    @pytest.mark.integration
    def test_hooks_fire_once_in_run_worker_with_multiprocess_executor(self, hooks_project, instance):
        """With a multiprocess executor, the pipeline hooks fire once in the run worker, the nodes in step processes."""
        result = execute_job(hooks_project, "ok_multi", instance)

        assert result.success
        records = hook_records(hooks_project)
        pipeline_records = [record for record in records if "pipeline" in record["hook"]]
        node_records = [record for record in records if "node" in record["hook"]]

        assert [record["hook"] for record in pipeline_records] == ["before_pipeline_run", "after_pipeline_run"]
        assert {record["pid"] for record in pipeline_records} == {os.getpid()}
        assert [record["hook"] for record in records][0] == "before_pipeline_run"
        assert [record["hook"] for record in records][-1] == "after_pipeline_run"
        assert sorted(record["node"] for record in node_records if record["hook"] == "after_node_run") == [
            "double",
            "double_again",
        ]
        assert os.getpid() not in {record["pid"] for record in node_records}

    @pytest.mark.parametrize(
        "job_name",
        ["failing", pytest.param("failing_multi", marks=pytest.mark.integration)],
    )
    def test_failure_fires_on_pipeline_error_and_not_after_pipeline_run(self, hooks_project, instance, job_name):
        """A failed step fires `on_pipeline_error` once, with the error raised in the node."""
        result = execute_job(hooks_project, job_name, instance)

        assert not result.success
        pipeline_hooks = [hook for hook in hook_names(hooks_project) if "pipeline" in hook]
        assert pipeline_hooks == ["before_pipeline_run", "on_pipeline_error"]

        error_record = next(record for record in hook_records(hooks_project) if record["hook"] == "on_pipeline_error")
        assert error_record["error_type"] == "ValueError"
        assert error_record["error"] == "node failed on purpose"
        assert error_record["pid"] == os.getpid()

    def test_run_config_override_of_kedro_run_reaches_run_params(self, hooks_project, instance):
        """Run config of the `kedro_run` resource overrides the run params given to the hooks."""
        _, kedro_runs = load_defs(hooks_project)
        kedro_run = kedro_runs.jobs["base__ok"].kedro_run

        run_config = {"resources": {"kedro_run": {"config": {**kedro_run.run_params, "runner": "overridden"}}}}
        result = execute_job(hooks_project, "ok", instance, run_config=run_config)

        assert result.success
        before = next(record for record in hook_records(hooks_project) if record["hook"] == "before_pipeline_run")
        assert before["runner"] == "overridden"

    def test_node_op_fails_when_the_executor_is_not_wrapped(self, hooks_project, instance, tmp_path):
        """A job using a plain Definitions executor fails in its first node op with the guidance message."""
        (tmp_path / "plain").mkdir()
        project = write_defs(hooks_project.project_path, tmp_path / "plain", executor="dg.in_process_executor")

        result = execute_job(project, "ok_default", instance)

        assert not result.success
        assert hook_names(project) == []
        step_failure = next(event for event in result.all_events if event.is_step_failure)
        assert PIPELINE_HOOKS_NOT_RUN_MESSAGE in str(step_failure.step_failure_data.error.to_string())


@dg.op
def noop():
    return None


_SEEN_EXECUTOR_CONFIGS: list[dict] = []


def _recording_in_process_creation_fn(init_context):
    _SEEN_EXECUTOR_CONFIGS.append(dict(init_context.executor_config))
    return dg.in_process_executor.executor_creation_fn(init_context)


_recording_in_process_executor = dg.ExecutorDefinition(
    name="recording_in_process",
    config_schema=dg.in_process_executor.config_schema,
    executor_creation_fn=_recording_in_process_creation_fn,
)


@dg.job(
    executor_def=with_kedro_hooks(_recording_in_process_executor.configured({"retries": {"disabled": {}}}), KedroRuns())
)
def configured_executor_job():
    noop()


class _DummyExecutor(dg.Executor):
    @property
    def retries(self):
        return RetryMode.DISABLED

    def execute(self, plan_context, execution_plan):
        return iter(())


class TestWithKedroHooks:
    """Tests for the executor definition returned by `with_kedro_hooks`."""

    def test_is_exported(self):
        """The wrapper and the in-process helper are exported from the package."""
        assert kedro_dagster.with_kedro_hooks is with_kedro_hooks
        assert kedro_dagster.execute_in_process is execute_in_process

    def test_keeps_name_schema_and_requirements(self):
        """The wrapped definition keeps the name, config schema and requirements of the inner one."""
        inner = dg.multiprocess_executor.configured({"max_concurrent": 3})
        wrapped = with_kedro_hooks(inner, KedroRuns())

        assert wrapped.name == inner.name
        assert wrapped.config_schema is inner.config_schema
        assert wrapped.get_requirements({}) == inner.get_requirements({})

    @pytest.mark.skipif(
        not hasattr(dg.Executor, "step_dependency_config"),
        reason="Dagster 1.10 has no step dependency setting",
    )
    def test_keeps_step_dependency_config(self):
        """The executor created by the wrapped definition keeps the step dependency setting of the inner one."""
        context = SimpleNamespace(
            executor_config={
                "retries": {"enabled": {}},
                "step_dependency_config": {"require_upstream_step_success": False},
            }
        )
        inner = dg.multiprocess_executor.executor_creation_fn(context)

        executor = with_kedro_hooks(dg.multiprocess_executor, KedroRuns()).executor_creation_fn(context)

        assert isinstance(executor, _KedroPipelineHooksExecutor)
        assert executor.step_dependency_config == inner.step_dependency_config
        assert executor.step_dependency_config.require_upstream_step_success is False

    def test_wrapping_twice_returns_the_same_definition(self):
        """Wrapping is idempotent."""
        wrapped = with_kedro_hooks(dg.in_process_executor, KedroRuns())

        assert with_kedro_hooks(wrapped, KedroRuns()) is wrapped

    def test_configured_wrapped_definition_is_not_wrapped_twice(self):
        """`.configured()` on a wrapped definition, then wrapped again, gives one hooks executor."""
        inner = dg.ExecutorDefinition(name="dummy", executor_creation_fn=lambda init_context: _DummyExecutor())
        rewrapped = with_kedro_hooks(with_kedro_hooks(inner, KedroRuns()).configured({}), KedroRuns())

        executor = rewrapped.executor_creation_fn(None)

        assert isinstance(executor, _KedroPipelineHooksExecutor)
        assert isinstance(executor._inner, _DummyExecutor)
        assert executor.retries == RetryMode.DISABLED

    def test_raises_without_executor_creation_function(self):
        """An executor definition without a creation function cannot be wrapped."""
        with pytest.raises(ValueError, match="has no executor creation function"):
            with_kedro_hooks(dg.ExecutorDefinition(name="empty"), KedroRuns())

    def test_configured_executor_keeps_its_config(self, instance):
        """Settings applied with `.configured()` reach the inner executor through the wrapper."""
        _SEEN_EXECUTOR_CONFIGS.clear()

        result = dg.execute_job(dg.reconstructable(configured_executor_job), instance=instance)

        assert result.success
        assert _SEEN_EXECUTOR_CONFIGS[-1]["retries"] == {"disabled": {}}

    def test_unregistered_job_runs_without_hooks(self, instance):
        """A job that is not in the mapping of Kedro jobs runs through the inner executor without the run tag."""
        result = dg.execute_job(dg.reconstructable(configured_executor_job), instance=instance)

        assert result.success
        assert PIPELINE_HOOKS_TAG not in instance.get_run_by_id(result.run_id).tags


class TestExecuteInProcess:
    """Tests for `kedro_dagster.execute_in_process`."""

    def test_success_fires_before_and_after_pipeline_run(self, hooks_project, instance):
        """A passing job fires `before_pipeline_run` and `after_pipeline_run` around the nodes."""
        definitions, kedro_runs = load_defs(hooks_project)
        job = definitions.get_job("base__ok")

        result = execute_in_process(job, kedro_runs, instance=instance)

        assert result.success
        assert hook_names(hooks_project) == [
            "before_pipeline_run",
            "before_node_run",
            "after_node_run",
            "before_node_run",
            "after_node_run",
            "after_pipeline_run",
        ]
        assert result.dagster_run.tags[PIPELINE_HOOKS_TAG] == "true"

    def test_keeps_given_run_id_and_tags(self, hooks_project, instance):
        """The given run ID and tags are kept, and the hooks tag is added."""
        definitions, kedro_runs = load_defs(hooks_project)
        job = definitions.get_job("base__ok")
        run_id = "7b3c7e5c-0d77-4a8a-9d55-1d1c8d6c1f5e"

        result = execute_in_process(job, kedro_runs, instance=instance, run_id=run_id, tags={"team": "data"})

        assert result.run_id == run_id
        assert hook_records(hooks_project)[0]["dagster_run_id"] == run_id
        assert result.dagster_run.tags["team"] == "data"
        assert result.dagster_run.tags[PIPELINE_HOOKS_TAG] == "true"

    def test_run_config_override_of_kedro_run_reaches_run_params(self, hooks_project, instance):
        """Run config of the `kedro_run` resource overrides the run params given to the hooks."""
        definitions, kedro_runs = load_defs(hooks_project)
        job = definitions.get_job("base__ok")
        kedro_run = kedro_runs.jobs["base__ok"].kedro_run

        run_config = {"resources": {"kedro_run": {"config": {**kedro_run.run_params, "runner": "overridden"}}}}
        result = execute_in_process(job, kedro_runs, instance=instance, run_config=run_config)

        assert result.success
        assert hook_records(hooks_project)[0]["runner"] == "overridden"

    def test_run_config_object_override_of_kedro_run_reaches_run_params(self, hooks_project, instance):
        """A `dg.RunConfig` that configures the `kedro_run` resource overrides the run params given to the hooks."""
        definitions, kedro_runs = load_defs(hooks_project)
        job = definitions.get_job("base__ok")
        kedro_run = kedro_runs.jobs["base__ok"].kedro_run

        run_config = dg.RunConfig(
            resources={"kedro_run": {"config": {**kedro_run.run_params, "runner": "from_object"}}}
        )
        result = execute_in_process(job, kedro_runs, instance=instance, run_config=run_config)

        assert result.success
        assert hook_records(hooks_project)[0]["runner"] == "from_object"

    def test_resources_override_of_kedro_run_reaches_run_params(self, hooks_project, instance):
        """A `kedro_run` resource passed in `resources` replaces the job's one in the run params given to the hooks."""
        definitions, kedro_runs = load_defs(hooks_project)
        job = definitions.get_job("base__ok")
        kedro_run = kedro_runs.jobs["base__ok"].kedro_run

        override = type(kedro_run)(**{**kedro_run.run_params, "runner": "from_resources"})
        result = execute_in_process(job, kedro_runs, instance=instance, resources={"kedro_run": override})

        assert result.success
        assert hook_records(hooks_project)[0]["runner"] == "from_resources"

    def test_failure_raises_and_fires_on_pipeline_error(self, hooks_project, instance):
        """With `raise_on_error=True`, the node error is raised after `on_pipeline_error` fired with it."""
        definitions, kedro_runs = load_defs(hooks_project)
        job = definitions.get_job("base__failing")

        with pytest.raises(ValueError, match="node failed on purpose"):
            execute_in_process(job, kedro_runs, instance=instance)

        assert [hook for hook in hook_names(hooks_project) if "pipeline" in hook] == [
            "before_pipeline_run",
            "on_pipeline_error",
        ]
        error_record = hook_records(hooks_project)[-1]
        assert error_record["error_type"] == "ValueError"
        assert error_record["error"] == "node failed on purpose"

    def test_failure_without_raise_fires_on_pipeline_error(self, hooks_project, instance):
        """With `raise_on_error=False`, the result is returned and `on_pipeline_error` gets the node error."""
        definitions, kedro_runs = load_defs(hooks_project)
        job = definitions.get_job("base__failing")

        result = execute_in_process(job, kedro_runs, instance=instance, raise_on_error=False)

        assert not result.success
        assert [hook for hook in hook_names(hooks_project) if "pipeline" in hook] == [
            "before_pipeline_run",
            "on_pipeline_error",
        ]
        error_record = hook_records(hooks_project)[-1]
        assert error_record["error_type"] == "ValueError"
        assert error_record["error"] == "node failed on purpose"

    def test_node_op_fails_with_plain_execute_in_process(self, hooks_project, instance):
        """`job.execute_in_process()` runs no pipeline hook, so the first node op fails with the guidance message."""
        job = hooks_project.repo.get_definition().get_job("base__ok")

        with pytest.raises(RuntimeError) as excinfo:
            job.execute_in_process(instance=instance)

        assert str(excinfo.value) == PIPELINE_HOOKS_NOT_RUN_MESSAGE
        assert hook_names(hooks_project) == []

    def test_unregistered_job_runs_without_hooks(self, instance):
        """A job that is not in the mapping of Kedro jobs is executed as is."""
        result = execute_in_process(configured_executor_job, KedroRuns(), instance=instance)

        assert result.success
        assert PIPELINE_HOOKS_TAG not in result.dagster_run.tags

    def test_takes_the_parameters_of_dagster_execute_in_process(self):
        """The helper takes every parameter of the installed `JobDefinition.execute_in_process`.

        When this fails after a Dagster upgrade, add the new parameter to the
        helper, to its docstring and to the forwarded arguments.
        """
        dagster_params = list(inspect.signature(dg.JobDefinition.execute_in_process).parameters)[1:]
        # The helper's own parameters are the job and the mapping of Kedro jobs.
        helper_params = list(inspect.signature(execute_in_process).parameters)[2:]

        assert helper_params == dagster_params


class _FakeKedroRun(dg.ConfigurableResource):
    runner: str = "fake"

    @property
    def run_params(self):
        return {"runner": self.runner}

    def after_context_created_hook(self):
        pass

    def after_catalog_created_hook(self):
        pass


class _RecordingHook:
    def __init__(self):
        self.calls = []
        self.before_error = None
        self.kedro_runs = KedroRuns()

    def before_pipeline_run(self, **kwargs):
        self.calls.append(("before_pipeline_run", kwargs))
        if self.before_error is not None:
            raise self.before_error

    def after_pipeline_run(self, **kwargs):
        self.calls.append(("after_pipeline_run", kwargs))

    def on_pipeline_error(self, **kwargs):
        self.calls.append(("on_pipeline_error", kwargs))


class _ScriptedExecutor(dg.Executor):
    """Executor that yields the given events, then raises the given error, if any."""

    def __init__(self, events, error=None):
        self._events = events
        self._error = error
        self.started = False

    @property
    def retries(self):
        return RetryMode.DISABLED

    def execute(self, plan_context, execution_plan):
        self.started = True
        yield from self._events
        if self._error is not None:
            raise self._error


def _step_failure(message):
    """Step failure event without a serialized error, whose error is a `RuntimeError` with `message`."""
    return SimpleNamespace(is_step_failure=True, step_failure_data=SimpleNamespace(error=None), message=message)


class TestExecutorWrapperErrors:
    """Errors raised while the wrapped executor iterates."""

    @pytest.fixture
    def hook(self):
        recording_hook = _RecordingHook()
        recording_hook.kedro_runs.jobs["fake_job"] = KedroJob(
            kedro_run=_FakeKedroRun(),
            pipeline="pipeline",
            hook_manager=SimpleNamespace(hook=recording_hook),
            catalog="catalog",
        )
        return recording_hook

    @staticmethod
    def _plan_context():
        added_tags = []
        return SimpleNamespace(
            dagster_run=SimpleNamespace(job_name="fake_job", run_id="run", run_config={}, tags={}, parent_run_id=None),
            instance=SimpleNamespace(add_run_tags=lambda run_id, tags: added_tags.append(tags)),
            added_tags=added_tags,
        )

    def test_error_of_the_inner_executor_fires_on_pipeline_error_and_is_raised(self, hook):
        """An error raised by the inner executor reaches `on_pipeline_error`, then propagates."""
        error = RuntimeError("executor broke")
        executor = _KedroPipelineHooksExecutor(
            _ScriptedExecutor([SimpleNamespace(is_step_failure=False)], error), hook.kedro_runs
        )

        with pytest.raises(RuntimeError, match="executor broke"):
            list(executor.execute(self._plan_context(), None))

        assert [name for name, _ in hook.calls] == ["before_pipeline_run", "on_pipeline_error"]
        assert hook.calls[1][1]["error"] is error

    def test_run_termination_fires_on_pipeline_error_without_yielding(self, hook):
        """Closing the event stream, as Dagster does on run termination, fires `on_pipeline_error` once."""
        events = [SimpleNamespace(is_step_failure=False), SimpleNamespace(is_step_failure=False)]
        plan_context = self._plan_context()
        stream = _KedroPipelineHooksExecutor(_ScriptedExecutor(events), hook.kedro_runs).execute(plan_context, None)

        assert next(stream) is events[0]
        stream.close()

        assert [name for name, _ in hook.calls] == ["before_pipeline_run", "on_pipeline_error"]
        assert isinstance(hook.calls[1][1]["error"], GeneratorExit)
        assert plan_context.added_tags == [{PIPELINE_HOOKS_TAG: "true"}]

    def test_executor_reads_only_the_mapping_it_was_given(self, hook):
        """Two wrappers with different mappings of Kedro jobs do not see each other's jobs."""
        other_hook = _RecordingHook()
        other_runs = KedroRuns(
            jobs={"other_job": KedroJob(_FakeKedroRun(), "pipeline", SimpleNamespace(hook=other_hook), "catalog")}
        )
        plan_context = self._plan_context()

        list(
            _KedroPipelineHooksExecutor(_ScriptedExecutor([]), other_runs).execute(
                plan_context, SimpleNamespace(step_keys_to_execute=["some_op"])
            )
        )

        assert hook.calls == []
        assert other_hook.calls == []
        assert plan_context.added_tags == []

        list(_KedroPipelineHooksExecutor(_ScriptedExecutor([]), hook.kedro_runs).execute(self._plan_context(), None))

        assert [name for name, _ in hook.calls] == ["before_pipeline_run", "after_pipeline_run"]
        assert other_hook.calls == []

    def test_step_failure_without_error_gives_a_runtime_error(self, hook):
        """A step failure event without a serialized error gives a `RuntimeError` with the event message."""
        failure = _step_failure("step stopped")

        list(
            _KedroPipelineHooksExecutor(_ScriptedExecutor([failure]), hook.kedro_runs).execute(
                self._plan_context(), None
            )
        )

        error = hook.calls[-1][1]["error"]
        assert hook.calls[-1][0] == "on_pipeline_error"
        assert type(error) is RuntimeError
        assert str(error) == "step stopped"

    def test_execute_in_process_failure_without_step_failure(self, hook):
        """A failed in-process run with no step failure gives a `RuntimeError` naming the run."""
        result = SimpleNamespace(success=False, all_events=[], run_id="run-123")
        job = SimpleNamespace(name="fake_job", execute_in_process=lambda **kwargs: result)

        assert execute_in_process(job, hook.kedro_runs, raise_on_error=False) is result

        error = hook.calls[-1][1]["error"]
        assert type(error) is RuntimeError
        assert str(error) == "The Dagster run run-123 failed."

    def test_several_step_failures_fire_on_pipeline_error_once_with_the_first(self, hook):
        """When several steps fail, `on_pipeline_error` fires once, with the error of the first failure."""
        failures = [_step_failure("first step stopped"), _step_failure("second step stopped")]

        list(
            _KedroPipelineHooksExecutor(_ScriptedExecutor(failures), hook.kedro_runs).execute(
                self._plan_context(), None
            )
        )

        assert [name for name, _ in hook.calls] == ["before_pipeline_run", "on_pipeline_error"]
        assert str(hook.calls[1][1]["error"]) == "first step stopped"

    def test_execute_in_process_several_step_failures_use_the_first(self, hook):
        """In process, `on_pipeline_error` gets the error of the first failed step."""
        failures = [_step_failure("first step stopped"), _step_failure("second step stopped")]
        result = SimpleNamespace(success=False, all_events=failures, run_id="run-123")
        job = SimpleNamespace(name="fake_job", execute_in_process=lambda **kwargs: result)

        execute_in_process(job, hook.kedro_runs, raise_on_error=False)

        assert [name for name, _ in hook.calls] == ["before_pipeline_run", "on_pipeline_error"]
        assert str(hook.calls[1][1]["error"]) == "first step stopped"

    def test_before_pipeline_run_error_stops_the_run(self, hook):
        """An error in `before_pipeline_run` propagates before the plan executes, without `on_pipeline_error`."""
        hook.before_error = RuntimeError("before hook broke")
        inner = _ScriptedExecutor([SimpleNamespace(is_step_failure=False)])
        plan_context = self._plan_context()

        with pytest.raises(RuntimeError, match="before hook broke"):
            list(_KedroPipelineHooksExecutor(inner, hook.kedro_runs).execute(plan_context, None))

        assert [name for name, _ in hook.calls] == ["before_pipeline_run"]
        assert not inner.started
        assert plan_context.added_tags == []

    def test_execute_in_process_before_pipeline_run_error_stops_the_run(self, hook):
        """In process, an error in `before_pipeline_run` propagates and the job is not executed."""
        hook.before_error = RuntimeError("before hook broke")
        calls = []
        job = SimpleNamespace(name="fake_job", execute_in_process=lambda **kwargs: calls.append(kwargs))

        with pytest.raises(RuntimeError, match="before hook broke"):
            execute_in_process(job, hook.kedro_runs)

        assert [name for name, _ in hook.calls] == ["before_pipeline_run"]
        assert calls == []

    @pytest.mark.parametrize("registered", [True, False])
    def test_execute_in_process_forwards_every_argument(self, hook, registered):
        """Every argument reaches `JobDefinition.execute_in_process`, for registered and other jobs."""
        calls = []
        result = SimpleNamespace(success=True, all_events=[], run_id="run-123")

        def fake_execute_in_process(**kwargs):
            calls.append(kwargs)
            return result

        job = SimpleNamespace(
            name="fake_job" if registered else "other_job", execute_in_process=fake_execute_in_process
        )
        arguments = {
            "run_config": {"ops": {}},
            "instance": "instance",
            "partition_key": "2024-01-01",
            "raise_on_error": False,
            "op_selection": ["double"],
            "asset_selection": [dg.AssetKey("a")],
            "run_id": "run-123",
            "input_values": {"x": 1},
            "tags": {"team": "data"},
            "resources": {"other": "resource"},
        }

        assert execute_in_process(job, hook.kedro_runs, **arguments) is result

        expected = {**arguments}
        if registered:
            expected["tags"] = {"team": "data", PIPELINE_HOOKS_TAG: "true"}
        assert calls == [expected]


class TestPipelineHooksCheck:
    """Tests for the check that node ops run in a run whose pipeline hooks fired."""

    def _context(self, instance, tags):
        dagster_run = instance.create_run_for_job(configured_executor_job, tags=tags)
        return SimpleNamespace(instance=instance, run_id=dagster_run.run_id)

    def test_passes_when_the_tag_is_set(self, instance):
        """No error when the run has the hooks tag."""
        check_pipeline_hooks_ran(self._context(instance, {PIPELINE_HOOKS_TAG: "true"}))

    def test_raises_when_the_tag_is_missing(self, instance):
        """A run without the hooks tag fails the check."""
        with pytest.raises(RuntimeError, match="did not run"):
            check_pipeline_hooks_ran(self._context(instance, {}))

    def test_raises_when_the_run_is_unknown(self, instance):
        """A run ID that the instance does not know fails the check."""
        with pytest.raises(RuntimeError, match="did not run"):
            check_pipeline_hooks_ran(SimpleNamespace(instance=instance, run_id="unknown"))


class TestErrorInfoToException:
    """Tests for rebuilding exceptions from serialized Dagster errors."""

    def test_rebuilds_class_name_message_and_cause(self):
        """The class name, message and cause of the serialized error are kept."""
        error_info = SimpleNamespace(
            cls_name="DagsterExecutionStepExecutionError",
            message='DagsterExecutionStepExecutionError: Error occurred while executing op "x":\n',
            cause=SimpleNamespace(cls_name="ValueError", message="ValueError: kaboom\n", cause=None),
        )

        error = _error_info_to_exception(error_info)

        assert type(error).__name__ == "DagsterExecutionStepExecutionError"
        assert str(error) == 'Error occurred while executing op "x":'
        assert type(error.__cause__).__name__ == "ValueError"
        assert str(error.__cause__) == "kaboom"

    def test_uses_exception_when_class_name_is_missing(self):
        """A missing class name gives a plain `Exception` subclass."""
        error = _error_info_to_exception(SimpleNamespace(cls_name=None, message="boom", cause=None))

        assert type(error).__name__ == "Exception"
        assert str(error) == "boom"


@pytest.fixture
def mlflow_project(project_scenario_factory, mlflow_tracking, defs_writer):
    """Kedro project with kedro-mlflow tracking to a SQLite database."""
    options = project_scenario_factory(
        KedroProjectOptions(
            env="base",
            dagster=DAGSTER_CONFIG,
            parameters={"value": 1},
            pipeline_registry_py=PIPELINE_REGISTRY,
        ),
        project_name="kedro-project-execution-mlflow",
    )
    tracking_uri = mlflow_tracking(options)
    project = defs_writer(options.project_path, disable_plugins=False)
    project.tracking_uri = tracking_uri
    return project


class TestKedroMlflowRegression:
    """kedro-mlflow ends the MLflow run of a failed op job with status FAILED."""

    @pytest.mark.parametrize("path", ["executor", "execute_in_process"])
    @pytest.mark.parametrize(("job_name", "expected_status"), [("failing", "FAILED"), ("ok", "FINISHED")])
    def test_mlflow_run_status_matches_the_job_result(self, mlflow_project, instance, path, job_name, expected_status):
        """`on_pipeline_error` runs in the run worker, where kedro-mlflow holds its run."""
        import mlflow

        try:
            if path == "executor":
                result = execute_job(mlflow_project, job_name, instance)
            else:
                definitions, kedro_runs = load_defs(mlflow_project)
                job = definitions.get_job(f"base__{job_name}")
                result = execute_in_process(job, kedro_runs, instance=instance, raise_on_error=False)
        finally:
            # Do not leave an MLflow run active for the next test.
            while mlflow.active_run() is not None:
                mlflow.end_run()

        runs = mlflow_runs(mlflow_project.tracking_uri)
        assert len(runs) == 1
        assert runs[0].info.status == expected_status
        # dagster-mlflow finds this MLflow run through the tag.
        assert runs[0].data.tags["dagster_run_id"] == result.run_id
