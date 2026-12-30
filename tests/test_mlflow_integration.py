# mypy: ignore-errors

"""Tests for MLflow integration in kedro-dagster."""

import sys
from types import SimpleNamespace

import dagster as dg
import pytest
from kedro.io import DataCatalog, MemoryDataset
from kedro.pipeline import Pipeline, node

from kedro_dagster.nodes import NodeTranslator


def dummy_func(x):
    """Simple function for testing."""
    return x * 2


@pytest.fixture(autouse=True)
def _skip_pipeline_hooks_check(mocker):
    """Skip the pipeline hooks check of node ops.

    These tests call node ops directly with `dg.build_op_context`, outside a
    Dagster run, so no executor fires the pipeline hooks.
    """
    mocker.patch("kedro_dagster.nodes.check_pipeline_hooks_ran")


@pytest.fixture
def simple_pipeline():
    """Create a simple pipeline for testing."""
    return Pipeline([
        node(
            func=dummy_func,
            inputs="input_data",
            outputs="output_data",
            name="test_node",
        )
    ])


@pytest.fixture
def simple_catalog():
    """Create a simple catalog for testing."""
    return DataCatalog(
        datasets={
            "input_data": MemoryDataset(),
            "output_data": MemoryDataset(),
        }
    )


class TestMlflowConfig:
    """Tests for MLflow configuration handling in NodeTranslator."""

    def test_accepts_mlflow_config(self, mocker):
        """Test that NodeTranslator accepts and stores mlflow_config parameter."""
        mock_config = SimpleNamespace(ui=SimpleNamespace(host="localhost", port=5000))

        node_translator = NodeTranslator(
            pipelines=[Pipeline([])],
            catalog=DataCatalog(),
            hook_manager=mocker.Mock(),
            run_id="test_run_config",
            named_resources={},
            env="base",
            mlflow_config=mock_config,
        )

        assert node_translator._mlflow_config == mock_config

    def test_accepts_none_config(self, mocker):
        """Test that NodeTranslator accepts None for mlflow_config."""
        node_translator = NodeTranslator(
            pipelines=[Pipeline([])],
            catalog=DataCatalog(),
            hook_manager=mocker.Mock(),
            run_id="test_run_none",
            named_resources={},
            env="base",
            mlflow_config=None,
        )

        assert node_translator._mlflow_config is None

    def test_creates_op_with_config(self, simple_pipeline, simple_catalog, mocker):
        """Test that ops can be created when mlflow_config is provided."""
        mocker.patch("kedro_dagster.nodes._get_node_group_name", return_value="test_pipeline")

        mock_config = SimpleNamespace(ui=SimpleNamespace(host="localhost", port=5000))

        node_translator = NodeTranslator(
            pipelines=[simple_pipeline],
            catalog=simple_catalog,
            hook_manager=mocker.Mock(),
            run_id="test_run_123",
            named_resources={},
            env="base",
            mlflow_config=mock_config,
        )

        test_node = simple_pipeline.nodes[0]
        op = node_translator.create_op(test_node)

        assert isinstance(op, dg.OpDefinition)
        assert op.name == "test_node"


class TestMlflowExecution:
    """Tests for op execution with MLflow integration."""

    def test_without_mlflow_resource(self, simple_pipeline, simple_catalog, mocker):
        """Test that op executes correctly when MLflow resource is not available."""
        mocker.patch("kedro_dagster.nodes._get_node_group_name", return_value="test_pipeline")

        node_translator = NodeTranslator(
            pipelines=[simple_pipeline],
            catalog=simple_catalog,
            hook_manager=mocker.Mock(),
            run_id="test_run_no_mlflow",
            named_resources={},
            env="base",
            mlflow_config=SimpleNamespace(ui=SimpleNamespace(host="localhost", port=5000)),
        )

        test_node = simple_pipeline.nodes[0]
        op_def = node_translator.create_op(test_node)

        context = dg.build_op_context(resources={"io_manager": dg.mem_io_manager}, op_config={})

        simple_catalog.save("input_data", 5)
        result = op_def(context, input_data=5)

        assert result == 10

    def test_with_no_active_run(self, simple_pipeline, simple_catalog, mocker):
        """Test that op executes correctly when MLflow resource exists but no active run."""
        mocker.patch("kedro_dagster.nodes._get_node_group_name", return_value="test_pipeline")

        mlflow_resource = mocker.Mock()
        named_resources = {"mlflow": dg.ResourceDefinition.hardcoded_resource(mlflow_resource)}

        node_translator = NodeTranslator(
            pipelines=[simple_pipeline],
            catalog=simple_catalog,
            hook_manager=mocker.Mock(),
            run_id="test_run_no_active",
            named_resources=named_resources,
            env="base",
            mlflow_config=SimpleNamespace(ui=SimpleNamespace(host="localhost", port=5000)),
        )

        test_node = simple_pipeline.nodes[0]
        op_def = node_translator.create_op(test_node)

        mock_mlflow = mocker.Mock()
        mock_mlflow.active_run.return_value = None

        mocker.patch.dict(sys.modules, {"mlflow": mock_mlflow})

        context = dg.build_op_context(
            resources={"mlflow": mlflow_resource, "io_manager": dg.mem_io_manager}, op_config={}
        )

        simple_catalog.save("input_data", 7)
        result = op_def(context, input_data=7)

        assert result == 14

    def test_with_active_run(self, simple_pipeline, simple_catalog, mocker):
        """Test that op captures MLflow metadata when an active run exists."""
        mocker.patch("kedro_dagster.nodes._get_node_group_name", return_value="test_pipeline")

        mlflow_resource = mocker.Mock()
        named_resources = {"mlflow": dg.ResourceDefinition.hardcoded_resource(mlflow_resource)}

        node_translator = NodeTranslator(
            pipelines=[simple_pipeline],
            catalog=simple_catalog,
            hook_manager=mocker.Mock(),
            run_id="test_run_active",
            named_resources=named_resources,
            env="base",
            mlflow_config=SimpleNamespace(ui=SimpleNamespace(host="localhost", port=5000)),
        )

        test_node = simple_pipeline.nodes[0]
        op_def = node_translator.create_op(test_node)

        mock_run_info = mocker.Mock()
        mock_run_info.experiment_id = "exp_123"
        mock_run_info.run_id = "run_456"

        mock_active_run = mocker.Mock()
        mock_active_run.info = mock_run_info

        mock_mlflow = mocker.Mock()
        mock_mlflow.active_run.return_value = mock_active_run
        mock_mlflow.get_tracking_uri.return_value = "http://localhost:5000"

        expected_url = "http://localhost:5000/#/experiments/exp_123/runs/run_456"
        mocker.patch("kedro_dagster.utils.get_mlflow_run_url", return_value=expected_url)

        mocker.patch.dict(sys.modules, {"mlflow": mock_mlflow})

        context = dg.build_op_context(
            resources={"mlflow": mlflow_resource, "io_manager": dg.mem_io_manager}, op_config={}
        )
        context.instance.add_run_tags = mocker.Mock()

        simple_catalog.save("input_data", 3)
        result = op_def(context, input_data=3)

        assert result == 6

        assert context.instance.add_run_tags.called
        call_args = context.instance.add_run_tags.call_args
        tags = call_args[0][1]
        assert tags["mlflow_experiment_id"] == "exp_123"
        assert tags["mlflow_run_id"] == "run_456"
        assert tags["mlflow_tracking_uri"] == "http://localhost:5000"
        assert tags["mlflow_run_url"] == expected_url


class TestMlflowMetadata:
    """Tests for MLflow metadata handling in asset materialization."""

    def test_url_metadata_value(self, mocker):
        """The op wraps the MLflow URL in MetadataValue.url on the event of a DagsterNothingDataset output.

        Outputs with a Kedro IO manager record their events in the IO manager, which
        attaches the same metadata (see `tests/test_catalog.py`).
        """
        from kedro_dagster.constants import NOTHING_OUTPUT
        from kedro_dagster.datasets import DagsterNothingDataset

        mocker.patch("kedro_dagster.nodes._get_node_group_name", return_value="test_pipeline")
        marker_pipeline = Pipeline([
            node(func=lambda x: NOTHING_OUTPUT, inputs="input_data", outputs="done", name="mark")
        ])
        marker_catalog = DataCatalog(datasets={"input_data": MemoryDataset(), "done": DagsterNothingDataset()})

        mlflow_resource = mocker.Mock()
        named_resources = {"mlflow": dg.ResourceDefinition.hardcoded_resource(mlflow_resource)}

        node_translator = NodeTranslator(
            pipelines=[marker_pipeline],
            catalog=marker_catalog,
            hook_manager=mocker.Mock(),
            run_id="test_run_metadata",
            named_resources=named_resources,
            env="base",
            mlflow_config=SimpleNamespace(ui=SimpleNamespace(host="localhost", port=5000)),
        )

        op_def = node_translator.create_op(marker_pipeline.nodes[0])

        mock_run_info = mocker.Mock()
        mock_run_info.experiment_id = "exp_999"
        mock_run_info.run_id = "run_888"

        mock_active_run = mocker.Mock()
        mock_active_run.info = mock_run_info

        mock_mlflow = mocker.Mock()
        mock_mlflow.active_run.return_value = mock_active_run
        mock_mlflow.get_tracking_uri.return_value = "https://mlflow.example.com"

        expected_url = "https://mlflow.example.com/#/experiments/exp_999/runs/run_888"
        mocker.patch("kedro_dagster.utils.get_mlflow_run_url", return_value=expected_url)

        mocker.patch.dict(sys.modules, {"mlflow": mock_mlflow})

        context = dg.build_op_context(
            resources={"mlflow": mlflow_resource, "io_manager": dg.mem_io_manager}, op_config={}
        )
        context.instance.add_run_tags = mocker.Mock()

        logged_events = []
        context.log_event = logged_events.append

        op_def(context, input_data=4)

        (materialization,) = logged_events
        assert isinstance(materialization, dg.AssetMaterialization)
        assert materialization.asset_key == dg.AssetKey(["base", "done"])

        assert materialization.metadata is not None
        assert "mlflow_experiment_id" in materialization.metadata
        assert "mlflow_run_id" in materialization.metadata
        assert "mlflow_tracking_uri" in materialization.metadata
        assert "mlflow_run_url" in materialization.metadata

        url_value = materialization.metadata["mlflow_run_url"]
        assert isinstance(url_value, dg.MetadataValue)
