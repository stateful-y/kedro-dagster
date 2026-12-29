# mypy: ignore-errors

from __future__ import annotations

import importlib

import dagster as dg
import pytest
from kedro.framework.project import pipelines
from kedro.framework.session import KedroSession
from kedro.framework.startup import bootstrap_project
from kedro.io import DataCatalog, MemoryDataset
from kedro.pipeline import Pipeline, node
from kedro.pipeline.node import Node
from kedro_datasets.pickle import PickleDataset

from kedro_dagster.catalog import CatalogTranslator
from kedro_dagster.nodes import NodeTranslator
from kedro_dagster.utils import format_node_name, is_nothing_asset_name, unformat_asset_name


def _get_node_producing_output(pipeline: Pipeline, dataset_name: str) -> Node:
    for n in pipeline.nodes:
        if dataset_name in n.outputs:
            return n
    raise AssertionError(f"No node produces dataset '{dataset_name}' in pipeline")


class TestNodeTranslatorOps:
    """Tests for basic op creation and resource wiring."""

    @pytest.mark.parametrize("env", ["base", "local"])
    def test_create_op_wires_resources(self, env, request):
        """Ensure create_op wires required IO-manager resources for file-backed datasets."""
        options = request.getfixturevalue(f"kedro_project_exec_filebacked_{env}")
        project_path = options.project_path
        package_name = options.package_name

        bootstrap_project(project_path)
        session = KedroSession.create(project_path=project_path, env=env)
        context = session.load_context()

        project_module = importlib.import_module("kedro.framework.project")
        project_module.configure_project(package_name)

        pipeline = project_module.pipelines.get("__default__")

        catalog_translator = CatalogTranslator(
            catalog=context.catalog,
            pipelines=[pipeline],
            hook_manager=context._hook_manager,
            env=env,
        )
        named_io_managers = catalog_translator.to_dagster()

        node_translator = NodeTranslator(
            pipelines=[pipeline],
            catalog=context.catalog,
            hook_manager=context._hook_manager,
            named_resources=named_io_managers,
            env=env,
            run_id=session.session_id,
        )

        node = _get_node_producing_output(pipeline, "output2_ds")
        op = node_translator.create_op(node)
        assert isinstance(op, dg.OpDefinition)

        assert f"{env}__output2_ds_io_manager" in op.required_resource_keys

    @pytest.mark.parametrize("env", ["base", "local"])
    def test_handles_no_output_node(self, env, request):
        """Create an op for a no-output node without an asset and only the after-hook output."""
        options = request.getfixturevalue(f"kedro_project_no_outputs_node_{env}")
        project_path = options.project_path
        package_name = options.package_name

        bootstrap_project(project_path)
        session = KedroSession.create(project_path=project_path, env=env)
        context = session.load_context()

        project_module = importlib.import_module("kedro.framework.project")
        project_module.configure_project(package_name)

        pipeline = project_module.pipelines.get("__default__")

        catalog_translator = CatalogTranslator(
            catalog=context.catalog,
            pipelines=[pipeline],
            hook_manager=context._hook_manager,
            env=env,
        )
        named_io_managers = catalog_translator.to_dagster()

        node_translator = NodeTranslator(
            pipelines=[pipeline],
            catalog=context.catalog,
            hook_manager=context._hook_manager,
            named_resources=named_io_managers,
            env=env,
            run_id=session.session_id,
        )

        no_out_node = next((n for n in pipeline.nodes if n.name == "sink"), None)

        named_ops, named_assets = node_translator.to_dagster()
        op_key = format_node_name(no_out_node.name)
        assert op_key in named_ops
        # No node of the project writes a persisted dataset, so there is no asset.
        assert named_assets == {}

        op = node_translator.create_op(no_out_node)
        out_keys = list(op.outs.keys())
        assert out_keys == []


class TestNodeTranslatorMultiIO:
    """Tests for nodes with multiple inputs and outputs."""

    @pytest.mark.parametrize(
        "kedro_project_multi_in_out_env",
        [
            ("multiple_inputs", "base"),
            ("multiple_inputs", "local"),
            ("multiple_outputs_tuple", "base"),
            ("multiple_outputs_tuple", "local"),
            ("multiple_outputs_dict", "base"),
            ("multiple_outputs_dict", "local"),
        ],
        indirect=True,
    )
    def test_handles_multiple_inputs_and_outputs(self, kedro_project_multi_in_out_env):
        """Translate nodes with multiple inputs/outputs into a valid Dagster op."""
        options = kedro_project_multi_in_out_env
        project_path = options.project_path
        env = options.env

        bootstrap_project(project_path)
        session = KedroSession.create(project_path=project_path, env=env)
        context = session.load_context()

        pipeline = pipelines.get("__default__")

        catalog_translator = CatalogTranslator(
            catalog=context.catalog,
            pipelines=[pipeline],
            hook_manager=context._hook_manager,
            env=env,
        )
        named_io_managers = catalog_translator.to_dagster()

        node_translator = NodeTranslator(
            pipelines=[pipeline],
            catalog=context.catalog,
            hook_manager=context._hook_manager,
            named_resources=named_io_managers,
            env=env,
            run_id=session.session_id,
        )

        node_multi_inputs = next((n for n in pipeline.nodes if len(n.inputs) > 1), None)
        node_multi_outputs = next((n for n in pipeline.nodes if len(n.outputs) > 1), None)

        if node_multi_inputs is not None:
            op = node_translator.create_op(node_multi_inputs)
            assert isinstance(op, dg.OpDefinition)
            assert set(op.ins.keys()) == {"a_cleaned", "b_cleaned"}
            assert set(op.outs.keys()) == {"sum"}

        elif node_multi_outputs is not None:
            op = node_translator.create_op(node_multi_outputs)
            assert isinstance(op, dg.OpDefinition)

            if node_multi_outputs.name == "split":
                expected_ins = {"input_numbers"}
                expected_outs = {"even_numbers", "odd_numbers"}
            elif node_multi_outputs.name == "fanout":
                expected_ins = {"input_value"}
                expected_outs = {"value_copy", "value_double"}
            else:
                pytest.fail(f"Unexpected multi-output node name: {node_multi_outputs.name}")

            assert set(op.ins.keys()) == expected_ins
            assert set(op.outs.keys()) == expected_outs

        else:
            pytest.fail("No multi-input or multi-output node found in pipeline")


class TestNodeTranslatorNothing:
    """Tests for Nothing dataset handling."""

    @pytest.mark.parametrize("env", ["base", "local"])
    def test_handles_nothing_datasets(self, env, request):
        """Handle Nothing datasets by exposing signaling ins/outs on generated ops."""
        options = request.getfixturevalue(f"kedro_project_nothing_assets_{env}")
        project_path = options.project_path

        bootstrap_project(project_path)
        session = KedroSession.create(project_path=project_path, env=env)
        context = session.load_context()

        pipeline = pipelines.get("__default__")

        catalog_translator = CatalogTranslator(
            catalog=context.catalog,
            pipelines=[pipeline],
            hook_manager=context._hook_manager,
            env=env,
        )
        named_io_managers = catalog_translator.to_dagster()

        node_translator = NodeTranslator(
            pipelines=[pipeline],
            catalog=context.catalog,
            hook_manager=context._hook_manager,
            named_resources=named_io_managers,
            env=env,
            run_id=session.session_id,
        )

        def _has_nothing_output(n):
            return any(is_nothing_asset_name(context.catalog, ds) for ds in n.outputs)

        def _has_nothing_input(n):
            return any(is_nothing_asset_name(context.catalog, ds) for ds in n.inputs)

        produce_node = next((n for n in pipeline.nodes if _has_nothing_output(n)), None)
        gated_node = next((n for n in pipeline.nodes if _has_nothing_input(n)), None)

        op_produce = node_translator.create_op(produce_node)
        op_gated = node_translator.create_op(gated_node)

        try:
            datasets_from_catalog = context.catalog.list()
        except AttributeError:
            datasets_from_catalog = context.catalog.filter()
        assert any(is_nothing_asset_name(context.catalog, name) for name in datasets_from_catalog)

        assert any(
            is_nothing_asset_name(context.catalog, unformat_asset_name(asset_name)) for asset_name in op_produce.outs
        )
        assert any(
            is_nothing_asset_name(context.catalog, unformat_asset_name(asset_name)) for asset_name in op_gated.ins
        )

        assert "start_signal" in op_produce.outs
        assert op_produce.outs["start_signal"].dagster_type.is_nothing is True

        assert "start_signal" in op_gated.ins
        assert op_gated.ins["start_signal"].dagster_type.is_nothing is True


class TestNodeTranslatorGroupName:
    """Tests for asset group_name metadata handling."""

    @pytest.mark.parametrize("env", ["base", "local"])
    def test_out_asset_params_includes_group_name(self, env, request):
        """Test that _get_out_asset_params returns group_name when requested."""
        options = request.getfixturevalue(f"kedro_project_group_name_metadata_{env}")
        project_path = options.project_path
        package_name = options.package_name

        bootstrap_project(project_path)
        session = KedroSession.create(project_path=project_path, env=env)
        context = session.load_context()

        project_module = importlib.import_module("kedro.framework.project")
        project_module.configure_project(package_name)

        pipeline = project_module.pipelines.get("__default__")

        catalog_translator = CatalogTranslator(
            catalog=context.catalog,
            pipelines=[pipeline],
            hook_manager=context._hook_manager,
            env=env,
        )
        named_io_managers = catalog_translator.to_dagster()

        node_translator = NodeTranslator(
            pipelines=[pipeline],
            catalog=context.catalog,
            hook_manager=context._hook_manager,
            named_resources=named_io_managers,
            env=env,
            run_id=session.session_id,
        )

        node = next(n for n in pipeline.nodes if n.name == "node1")

        out_params = node_translator._get_out_asset_params(
            dataset_name="output_custom_group",
            asset_name="output_custom_group",
            node=node,
            return_group_name=True,
        )

        assert "group_name" in out_params, "group_name should be in params when return_group_name=True"
        assert out_params["group_name"] == "custom_output_group", (
            f"Expected group_name 'custom_output_group', got '{out_params['group_name']}'"
        )

        out_params_no_group = node_translator._get_out_asset_params(
            dataset_name="output_custom_group",
            asset_name="output_custom_group",
            node=node,
            return_group_name=False,
        )

        assert "group_name" not in out_params_no_group, (
            "group_name should not be in params when return_group_name=False"
        )

    @pytest.mark.parametrize("env", ["base", "local"])
    def test_group_name_removed_from_asset_metadata(self, env, request):
        """Test that group_name is removed from metadata dict and not duplicated."""
        options = request.getfixturevalue(f"kedro_project_group_name_metadata_{env}")
        project_path = options.project_path
        package_name = options.package_name

        bootstrap_project(project_path)
        session = KedroSession.create(project_path=project_path, env=env)
        context = session.load_context()

        project_module = importlib.import_module("kedro.framework.project")
        project_module.configure_project(package_name)

        pipeline = project_module.pipelines.get("__default__")

        catalog_translator = CatalogTranslator(
            catalog=context.catalog,
            pipelines=[pipeline],
            hook_manager=context._hook_manager,
            env=env,
        )
        named_io_managers = catalog_translator.to_dagster()

        node_translator = NodeTranslator(
            pipelines=[pipeline],
            catalog=context.catalog,
            hook_manager=context._hook_manager,
            named_resources=named_io_managers,
            env=env,
            run_id=session.session_id,
        )

        _, named_assets = node_translator.to_dagster()

        # node0 and its readers are linked by an in-memory dataset, so they share one asset.
        node0_asset = named_assets.get("node0_set")
        assert node0_asset is not None, f"Asset node0_set not found. Available: {list(named_assets.keys())}"

        (spec,) = [spec for spec in node0_asset.specs if "output_custom_group" in spec.key.path]
        assert spec.group_name == "custom_output_group"
        assert "group_name" not in spec.metadata

        # The specification of an input that no node writes follows the same rule.
        input_spec = named_assets["input_ds"]
        assert input_spec.group_name == "custom_external_group"
        assert "group_name" not in input_spec.metadata


def _no_output(x):
    return None


def _one_output(x):
    return 2 * x


def _two_outputs(x):
    return x, 2 * x


class TestNodeOpReturnValue:
    """The value a node op returns for nodes with zero, one or two outputs."""

    @pytest.mark.parametrize(
        ("func", "outputs", "expected"),
        [
            (_no_output, None, None),
            (_one_output, "out_a", 10),
            (_two_outputs, ["out_a", "out_b"], (5, 10)),
        ],
        ids=["no_output", "one_output", "two_outputs"],
    )
    def test_returns_none_value_or_tuple(self, mocker, func, outputs, expected):
        """No output gives `None`, one output its value, and several outputs a tuple in output order."""
        # The op is called directly, outside a Dagster run, so no executor fires the pipeline hooks.
        mocker.patch("kedro_dagster.nodes.check_pipeline_hooks_ran")
        mocker.patch("kedro_dagster.nodes._get_node_group_name", return_value="test_pipeline")
        pipeline = Pipeline([node(func=func, inputs="input_data", outputs=outputs, name="test_node")])
        catalog = DataCatalog(
            datasets={name: MemoryDataset() for name in ["input_data", "out_a", "out_b"]},
        )
        op_def = NodeTranslator(
            pipelines=[pipeline],
            catalog=catalog,
            hook_manager=mocker.Mock(),
            run_id="test_run",
            named_resources={},
            env="base",
        ).create_op(pipeline.nodes[0])

        result = op_def(dg.build_op_context(resources={"io_manager": dg.mem_io_manager}, op_config={}), input_data=5)

        assert result == expected


class TestTranslatorMethodsBeforeToDagster:
    """`create_asset` and `create_op` give the same result with and without a call of `to_dagster`."""

    @pytest.fixture
    def make_translator(self, mocker):
        """Return a function that builds a translator of a node with a persisted and an unread in-memory output."""
        mocker.patch("kedro_dagster.nodes._get_node_group_name", return_value="test_pipeline")

        def make():
            pipeline = Pipeline([
                node(_two_outputs, "raw", ["cleaned", "scratch"], name="clean"),
                node(_no_output, "scratch", None, name="audit"),
            ])
            catalog = DataCatalog(
                datasets={name: PickleDataset(filepath=f"{name}.pkl") for name in ("raw", "cleaned")}
                | {"scratch": MemoryDataset()}
            )
            return NodeTranslator(
                pipelines=[pipeline],
                catalog=catalog,
                hook_manager=mocker.Mock(),
                run_id="test_run",
                named_resources={},
                env="base",
            )

        return make

    def test_create_asset_alone(self, make_translator):
        """`create_asset` builds the asset of a set, with the op that `create_op` returns."""
        translator = make_translator()
        (asset_plan,) = translator._plan().assets

        asset = translator.create_asset(asset_plan)

        assert asset.keys == {dg.AssetKey(["base", "cleaned"])}
        clean = translator._nodes["clean"]
        assert asset.node_def.node_named("clean").definition is translator.create_op(clean)

    def test_create_op_alone(self, make_translator):
        """An output that no node of the asset graph reads is optional before and after `to_dagster`."""
        before = make_translator()
        after = make_translator()
        named_ops, _ = after.to_dagster()

        op = before.create_op(before._nodes["clean"])

        assert {name: out.is_required for name, out in op.outs.items()} == {"cleaned": True, "scratch": False}
        assert after.create_op(after._nodes["clean"]) is named_ops["clean"]
        assert {name: out.is_required for name, out in named_ops["clean"].outs.items()} == {
            "cleaned": True,
            "scratch": False,
        }
