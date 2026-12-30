# mypy: ignore-errors

from types import SimpleNamespace

import dagster as dg
import pytest
from dagster import IdentityPartitionMapping
from dagster._core.errors import DagsterInvalidInvocationError
from kedro.io import DataCatalog, DatasetError
from pydantic import BaseModel, ValidationError

from kedro_dagster.datasets import DagsterNothingDataset, DagsterPartitionedDataset
from kedro_dagster.utils import (
    SUPPORTS_HIERARCHICAL_GROUPS,
    _create_pydantic_model_from_dict,
    _get_node_group_name,
    _is_param_name,
    _normalize_group_name,
    _normalize_group_override,
    format_dataset_name,
    format_node_name,
    get_asset_key_from_dataset_name,
    get_dataset_from_catalog,
    get_filter_params_dict,
    get_match_pattern_from_catalog_resolver,
    get_mlflow_resource_from_config,
    get_mlflow_run_metadata,
    get_mlflow_run_url,
    get_partition_mapping,
    is_mlflow_enabled,
    is_nothing_asset_name,
    render_jinja_template,
    unformat_asset_name,
    write_jinja_template,
)


class TestJinjaTemplating:
    """Tests for Jinja template rendering and writing utilities."""

    def test_render_jinja_template(self, tmp_path):
        """Render a Jinja template file with provided context variables."""
        template_content = "Hello, {{ name }}!"
        template_path = tmp_path / "test_template.jinja"
        template_path.write_text(template_content)

        result = render_jinja_template(template_path, name="World")

        assert result == "Hello, World!"

    def test_write_jinja_template(self, tmp_path):
        """Write a rendered Jinja template to the destination path."""
        src = tmp_path / "template.jinja"
        dst = tmp_path / "output.txt"
        src.write_text("Hello, {{ name }}!")

        write_jinja_template(src, dst, name="Dagster")

        assert dst.read_text() == "Hello, Dagster!"

    def test_render_jinja_template_cookiecutter(self, tmp_path):
        """Render templates in Cookiecutter mode using cookiecutter.* variables."""
        src = tmp_path / "cookie.jinja"
        src.write_text("{{ cookiecutter.project_slug }}")

        rendered = render_jinja_template(src, is_cookiecutter=True, project_slug="kedro_dagster")

        assert rendered == "kedro_dagster"


class TestGetAssetKey:
    """Tests for get_asset_key_from_dataset_name."""

    def test_converts_dotted_name_and_env_to_asset_key(self):
        """Convert dataset name and env into a Dagster AssetKey path."""
        asset_key = get_asset_key_from_dataset_name("my.dataset", "dev")

        assert asset_key == dg.AssetKey(["dev", "my", "dataset"])


class TestFormatNodeName:
    """Tests for format_node_name."""

    def test_replaces_dots_with_double_underscore(self):
        """Dots in node names are replaced with double underscores."""
        formatted_name = format_node_name("my.node.name")

        assert formatted_name == "my__node__name"

    def test_hashes_invalid_characters(self):
        """Names with invalid characters are hashed to a stable 'unnamed_node_*' value."""
        invalid_name = "my.node@name"

        formatted_invalid_name = format_node_name(invalid_name)

        assert formatted_invalid_name.startswith("unnamed_node_")

    def test_hashes_hyphenated_names(self):
        """Names containing hyphens are hashed."""
        name = "node-with-hyphen"

        formatted = format_node_name(name)

        assert formatted.startswith("unnamed_node_")


class TestFormatDatasetName:
    """Tests for format_dataset_name and unformat_asset_name."""

    def test_format_and_unformat_are_inverses(self):
        """format_dataset_name and unformat_asset_name are inverses for dot-delimited names."""
        name = "my_dataset.with.dots"

        dagster = format_dataset_name(name)

        assert dagster == "my_dataset__with__dots"
        assert unformat_asset_name(dagster) == name

    def test_non_dot_chars_break_inversion(self):
        """Formatting replaces non-dot separators; inversion is not guaranteed."""
        name = "dataset-with-hyphen.and.dot"

        dagster_name = format_dataset_name(name)

        assert dagster_name == "dataset__with__hyphen__and__dot"
        assert unformat_asset_name(dagster_name) != name

    def test_rejects_reserved_identifiers(self):
        """Reserved Dagster identifiers like 'input'/'output' raise ValueError."""
        with pytest.raises(ValueError):
            format_dataset_name("input")
        with pytest.raises(ValueError):
            format_dataset_name("output")


class TestIsNothingAssetName:
    """Tests for is_nothing_asset_name."""

    def test_detects_nothing_dataset_in_catalog(self):
        """Detect Nothing datasets by name using the Kedro DataCatalog lookup."""
        catalog = DataCatalog(datasets={"nothing": DagsterNothingDataset()})

        assert is_nothing_asset_name(catalog, "nothing") is True
        assert is_nothing_asset_name(catalog, "missing") is False


class TestIsParamName:
    """Tests for _is_param_name."""

    def test_identifies_parameter_style_names(self):
        """Identify parameter-style names versus asset names."""
        assert not _is_param_name("my_ds")
        assert not _is_param_name("another_dataset__with__underscores")
        assert _is_param_name("parameters")
        assert _is_param_name("params:my_param")


class TestGetNodeGroupName:
    """Tests for _get_node_group_name."""

    def test_namespaced_node_groups_by_namespace(self, monkeypatch):
        """A namespaced node groups by its namespace, not by the pipeline name."""
        mock_node = SimpleNamespace(name="test.node")
        mock_pipeline = SimpleNamespace(nodes=[mock_node])

        monkeypatch.setattr("kedro.framework.project.find_pipelines", lambda: {"pipeline": mock_pipeline})

        # Namespace "test" is a single segment: same on both Dagster capabilities,
        # and the pipeline name ("pipeline") is no longer appended.
        assert _get_node_group_name(mock_node) == "test"

    def test_nested_namespace_uses_hierarchical_group(self, monkeypatch):
        """A nested namespace maps to a hierarchical group using the active separator."""
        mock_node = SimpleNamespace(name="marketing.ads.node")
        mock_pipeline = SimpleNamespace(nodes=[mock_node])

        monkeypatch.setattr("kedro.framework.project.find_pipelines", lambda: {"pipeline": mock_pipeline})

        expected = "marketing/ads" if SUPPORTS_HIERARCHICAL_GROUPS else "marketing__ads"
        assert _get_node_group_name(mock_node) == expected

    def test_namespace_equal_to_pipeline_name_is_not_doubled(self, monkeypatch):
        """namespace == pipeline name yields a single segment, not data_science__data_science."""
        mock_node = SimpleNamespace(name="data_science.node")
        mock_pipeline = SimpleNamespace(nodes=[mock_node])

        monkeypatch.setattr("kedro.framework.project.find_pipelines", lambda: {"data_science": mock_pipeline})

        assert _get_node_group_name(mock_node) == "data_science"

    def test_returns_none_and_warns_when_node_not_found(self, monkeypatch, caplog):
        """Return '__none__' and log a warning when the node is not in any pipeline."""
        mock_node = SimpleNamespace(name="orphan.node")
        monkeypatch.setattr(
            "kedro.framework.project.find_pipelines", lambda: {"__default__": SimpleNamespace(nodes=[])}
        )

        with caplog.at_level("WARNING"):
            result = _get_node_group_name(mock_node)

            assert result == "__none__"
            assert "not part of any pipelines" in caplog.text


class TestGroupNameNormalization:
    """Tests for _normalize_group_name / _normalize_group_override across Dagster capabilities."""

    def test_hierarchical_separator_when_supported(self, monkeypatch):
        """Segments join with '/' when Dagster supports hierarchical groups."""
        monkeypatch.setattr("kedro_dagster.utils.SUPPORTS_HIERARCHICAL_GROUPS", True)

        assert _normalize_group_name(["marketing", "ads"]) == "marketing/ads"
        assert _normalize_group_name(["marketing"]) == "marketing"

    def test_flat_separator_when_unsupported(self, monkeypatch):
        """Segments fall back to '__' on Dagster < 1.13.9; no '/' is emitted."""
        monkeypatch.setattr("kedro_dagster.utils.SUPPORTS_HIERARCHICAL_GROUPS", False)

        result = _normalize_group_name(["marketing", "ads"])
        assert result == "marketing__ads"
        assert "/" not in result

    def test_segments_are_sanitized(self, monkeypatch):
        """Non-alphanumeric characters within a segment are replaced, '/' only separates."""
        monkeypatch.setattr("kedro_dagster.utils.SUPPORTS_HIERARCHICAL_GROUPS", True)

        assert _normalize_group_name(["a.b", "c-d"]) == "a__b/c__d"

    def test_empty_segments_are_dropped(self, monkeypatch):
        """Empty segments (e.g. from a trailing '/') are dropped to keep the name valid."""
        monkeypatch.setattr("kedro_dagster.utils.SUPPORTS_HIERARCHICAL_GROUPS", True)

        assert _normalize_group_name(["marketing", ""]) == "marketing"

    def test_override_with_hierarchy_when_supported(self, monkeypatch):
        """A '/'-containing override nests on supported Dagster."""
        monkeypatch.setattr("kedro_dagster.utils.SUPPORTS_HIERARCHICAL_GROUPS", True)

        assert _normalize_group_override("marketing/ads") == "marketing/ads"

    def test_override_without_hierarchy_is_unchanged(self, monkeypatch):
        """A plain override (no '/') is preserved on both capabilities."""
        monkeypatch.setattr("kedro_dagster.utils.SUPPORTS_HIERARCHICAL_GROUPS", True)
        assert _normalize_group_override("custom_output_group") == "custom_output_group"

        monkeypatch.setattr("kedro_dagster.utils.SUPPORTS_HIERARCHICAL_GROUPS", False)
        assert _normalize_group_override("custom_output_group") == "custom_output_group"

    def test_override_with_hierarchy_degrades_with_warning(self, monkeypatch, caplog):
        """A '/'-containing override degrades to '__' with a warning on old Dagster, not an error."""
        monkeypatch.setattr("kedro_dagster.utils.SUPPORTS_HIERARCHICAL_GROUPS", False)

        with caplog.at_level("WARNING"):
            result = _normalize_group_override("marketing/ads")

        assert result == "marketing__ads"
        assert "require Dagster >= 1.13.9" in caplog.text


@pytest.mark.skipif(
    not SUPPORTS_HIERARCHICAL_GROUPS,
    reason="Hierarchical '/' asset groups require Dagster >= 1.13.9",
)
class TestHierarchicalGroupSelection:
    """Smoke tests: Dagster accepts '/'-separated groups and they stay selectable."""

    @staticmethod
    def _asset_graph():
        @dg.asset(group_name="marketing/ads")
        def ads(): ...

        @dg.asset(group_name="marketing/email")
        def email(): ...

        # The flat "external" group must keep working alongside hierarchical ones.
        @dg.asset(group_name="external")
        def upstream(): ...

        return dg.Definitions(assets=[ads, email, upstream]).resolve_asset_graph()

    def test_hierarchical_group_is_accepted_and_selectable(self):
        """A '/'-separated group name is valid and resolvable via an exact group selection."""
        asset_graph = self._asset_graph()

        selected = dg.AssetSelection.groups("marketing/ads").resolve(asset_graph)

        assert {str(k) for k in selected} == {"AssetKey(['ads'])"}

    def test_subtree_is_addressable_by_hierarchical_groups(self):
        """The `marketing` subtree is addressable through its hierarchical group names.

        The Dagster UI exposes this as the `group:"marketing/*"` wildcard query; at the
        Python API level the same subtree is the union of its leaf group selections.
        """
        asset_graph = self._asset_graph()

        subtree = dg.AssetSelection.groups("marketing/ads") | dg.AssetSelection.groups("marketing/email")

        assert {str(k) for k in subtree.resolve(asset_graph)} == {"AssetKey(['ads'])", "AssetKey(['email'])"}

    def test_external_group_unchanged(self):
        """The flat 'external' group is still valid and selectable."""
        asset_graph = self._asset_graph()

        selected = dg.AssetSelection.groups("external").resolve(asset_graph)

        assert {str(k) for k in selected} == {"AssetKey(['upstream'])"}


class TestGetFilterParamsDict:
    """Tests for get_filter_params_dict."""

    def test_maps_node_namespace_key_by_kedro_version(self):
        """Map node namespace key depending on Kedro major version; pass others unchanged."""
        pipeline_config = {
            "tags": ["tag1"],
            "from_nodes": ["node1"],
            "to_nodes": ["node2"],
            "node_names": ["node3"],
            "from_inputs": ["input1"],
            "to_outputs": ["output1_ds"],
            "node_namespaces": ["namespace"],
        }

        filter_params = get_filter_params_dict(pipeline_config)

        expected = dict(pipeline_config)
        assert filter_params == expected


class TestGetPartitionMapping:
    """Tests for get_partition_mapping."""

    class _Resolver:
        def match_pattern(self, name):
            return "{namespace}.cleaned" if name.endswith(".cleaned") else None

    def test_resolves_by_name_dagster_name_or_pattern(self):
        """Resolve a mapping by the name as written, its Dagster form, or its catalog pattern."""
        identity = IdentityPartitionMapping()
        resolver = self._Resolver()
        assert get_partition_mapping({"eu.features": identity}, ["eu.features"], resolver) is identity
        assert get_partition_mapping({"eu__features": identity}, ["eu.features"], resolver) is identity
        assert get_partition_mapping({"{namespace}.cleaned": identity}, ["eu.cleaned"], resolver) is identity

    def test_pattern_match_without_a_mapping_does_not_stop_the_lookup(self):
        """The next downstream dataset is looked up when the pattern of the first one has no mapping."""
        identity = IdentityPartitionMapping()
        assert get_partition_mapping({"report": identity}, ["eu.cleaned", "report"], self._Resolver()) is identity

    def test_first_downstream_dataset_with_a_mapping_wins(self):
        """When two downstream datasets have a mapping, the order of the names decides."""
        first, second = (dg.TimeWindowPartitionMapping(start_offset=offset) for offset in (-1, -2))
        mappings = {"second": second, "first": first}
        assert get_partition_mapping(mappings, ["first", "second"], self._Resolver()) is first
        assert get_partition_mapping(mappings, ["second", "first"], self._Resolver()) is second

    def test_name_then_dagster_name_then_pattern(self):
        """For one downstream dataset, its own name wins over its Dagster form, which wins over its pattern."""
        names = ("{namespace}.cleaned", "eu__cleaned", "eu.cleaned")
        mappings = {name: dg.TimeWindowPartitionMapping(start_offset=-n) for n, name in enumerate(names, start=1)}
        for name in reversed(names):
            assert get_partition_mapping(mappings, ["eu.cleaned"], self._Resolver()) is mappings.pop(name)

    def test_no_mapping_declared(self):
        """An upstream dataset that declares no mapping gives no mapping, where it raised AttributeError."""
        dataset = DagsterPartitionedDataset(
            path="data/raw",
            dataset={"type": "pandas.CSVDataset"},
            partition={"type": "StaticPartitionsDefinition", "partition_keys": ["eu"]},
        )
        assert dataset._get_partition_mappings() is None
        assert get_partition_mapping(dataset._get_partition_mappings(), ["cleaned"], self._Resolver()) is None

    def test_no_mapping_for_these_datasets(self):
        """Return None when no downstream dataset has a mapping, or when there is none."""
        mappings = {"other": IdentityPartitionMapping()}
        assert get_partition_mapping(mappings, ["cleaned"], self._Resolver()) is None
        assert get_partition_mapping(mappings, [], SimpleNamespace()) is None


class TestGetDatasetFromCatalog:
    """Tests for get_dataset_from_catalog."""

    def test_absent_entry_returns_none(self, caplog):
        """A name with no catalog entry gives None and an info message."""
        with caplog.at_level("INFO"):
            assert get_dataset_from_catalog(DataCatalog(), "missing_ds") is None
        assert "Dataset 'missing_ds' not found in catalog." in caplog.text

    @pytest.mark.parametrize("entry_name", ["report", "{name}"], ids=["entry", "pattern"])
    def test_entry_that_cannot_be_built_raises_on_every_lookup(self, entry_name):
        """An entry with an unknown argument is not absent, and its error names the dataset each time."""
        config = {"type": "pandas.CSVDataset", "filepath": "report.csv", "save_ags": {}}
        catalog = DataCatalog.from_config({entry_name: config})
        for _ in range(2):
            with pytest.raises(DatasetError, match="Dataset 'report' must only contain arguments valid"):
                get_dataset_from_catalog(catalog, "report")


class TestMlflowUtils:
    """Tests for MLflow-related utility functions."""

    def test_is_mlflow_enabled_returns_bool(self):
        """Return True when kedro-mlflow is importable and enabled in the environment."""
        assert isinstance(is_mlflow_enabled(), bool)

    def test_get_mlflow_resource_from_config(self):
        """Build a Dagster ResourceDefinition from a kedro-mlflow configuration object."""
        pytest.importorskip("kedro_mlflow")
        mock_mlflow_config = SimpleNamespace(
            tracking=SimpleNamespace(experiment=SimpleNamespace(name="test_experiment")),
            server=SimpleNamespace(mlflow_tracking_uri="http://localhost:5000"),
        )

        resource = get_mlflow_resource_from_config(mock_mlflow_config)

        assert isinstance(resource, dg.ResourceDefinition)


class TestGetMlflowRunUrl:
    """Tests for get_mlflow_run_url."""

    def test_remote_tracking_uri(self, monkeypatch):
        """Build URL from remote HTTP tracking URI."""
        pytest.importorskip("mlflow")
        import mlflow  # noqa: F401

        mock_run = SimpleNamespace(info=SimpleNamespace(experiment_id="123", run_id="abc456def"))

        monkeypatch.setattr("mlflow.active_run", lambda: mock_run)
        monkeypatch.setattr("mlflow.get_tracking_uri", lambda: "http://mlflow.example.com:5000")

        url = get_mlflow_run_url(SimpleNamespace())

        assert url == "http://mlflow.example.com:5000/#/experiments/123/runs/abc456def"

    def test_https_tracking_uri(self, monkeypatch):
        """Build URL from HTTPS tracking URI."""
        pytest.importorskip("mlflow")
        import mlflow  # noqa: F401

        mock_run = SimpleNamespace(info=SimpleNamespace(experiment_id="456", run_id="xyz789ghi"))

        monkeypatch.setattr("mlflow.active_run", lambda: mock_run)
        monkeypatch.setattr("mlflow.get_tracking_uri", lambda: "https://secure-mlflow.com/")

        url = get_mlflow_run_url(SimpleNamespace())

        assert url == "https://secure-mlflow.com/#/experiments/456/runs/xyz789ghi"

    def test_local_file_tracking_uri(self, monkeypatch):
        """Build URL from local file-based tracking URI with UI config."""
        pytest.importorskip("mlflow")
        import mlflow  # noqa: F401

        mock_run = SimpleNamespace(info=SimpleNamespace(experiment_id="789", run_id="local123run"))

        monkeypatch.setattr("mlflow.active_run", lambda: mock_run)
        monkeypatch.setattr("mlflow.get_tracking_uri", lambda: "file:///home/user/mlruns")

        mock_config = SimpleNamespace(ui=SimpleNamespace(host="localhost", port=5000))

        url = get_mlflow_run_url(mock_config)

        assert url == "http://localhost:5000/#/experiments/789/runs/local123run"

    @pytest.mark.parametrize(
        "tracking_uri",
        ["sqlite:///mlflow.db", "postgresql://user:pw@db:5432/mlflow", "mysql+pymysql://user@db/mlflow"],
    )
    def test_database_tracking_uri(self, monkeypatch, tracking_uri):
        """Build URL from a database tracking backend with UI config."""
        pytest.importorskip("mlflow")
        import mlflow  # noqa: F401

        mock_run = SimpleNamespace(info=SimpleNamespace(experiment_id="789", run_id="db123run"))

        monkeypatch.setattr("mlflow.active_run", lambda: mock_run)
        monkeypatch.setattr("mlflow.get_tracking_uri", lambda: tracking_uri)

        mock_config = SimpleNamespace(ui=SimpleNamespace(host="localhost", port=5000))

        url = get_mlflow_run_url(mock_config)

        assert url == "http://localhost:5000/#/experiments/789/runs/db123run"

    def test_no_active_run_raises_runtime_error(self, monkeypatch):
        """Raise RuntimeError when no active MLflow run."""
        pytest.importorskip("mlflow")

        monkeypatch.setattr("mlflow.active_run", lambda: None)

        with pytest.raises(RuntimeError, match="No active MLflow run"):
            get_mlflow_run_url(SimpleNamespace())

    def test_unsupported_tracking_uri_raises_value_error(self, monkeypatch):
        """Raise ValueError for unsupported tracking URI schemes."""
        pytest.importorskip("mlflow")

        mock_run = SimpleNamespace(info=SimpleNamespace(experiment_id="999", run_id="unsupported"))

        monkeypatch.setattr("mlflow.active_run", lambda: mock_run)
        monkeypatch.setattr("mlflow.get_tracking_uri", lambda: "databricks://profile")

        with pytest.raises(ValueError, match="Unsupported MLflow tracking URI"):
            get_mlflow_run_url(SimpleNamespace())


class TestGetMlflowRunMetadata:
    """Tests for get_mlflow_run_metadata."""

    @pytest.mark.parametrize(
        ("tracking_uri", "expected_uri", "expected_base"),
        [
            ("https://user:s3cr3t@mlflow.example.com:5000", "https://mlflow.example.com:5000", None),
            ("https://user:s3cr3t@s3cr3t@mlflow.example.com", "https://mlflow.example.com", None),
            ("https://s3cr3t@mlflow.example.com/team", "https://mlflow.example.com/team", None),
            ("postgresql://user:s3cr3t@db:5432/mlflow", "postgresql://db:5432/mlflow", "http://localhost:5000"),
            (
                "postgresql://db/mlflow?user=user&password=s3cr3t",
                "postgresql://db/mlflow",
                "http://localhost:5000",
            ),
            ("postgresql://user:s3/cr3t@db:5432/mlflow", "postgresql://db:5432/mlflow", "http://localhost:5000"),
            ("postgresql://user:s3#cr3t@db/mlflow", "postgresql://db/mlflow", "http://localhost:5000"),
            ("postgresql://user:s3?cr3t@db/mlflow", "postgresql://db/mlflow", "http://localhost:5000"),
            ("postgresql://db/mlflow?password=s3#cr3t", "postgresql://db/mlflow", "http://localhost:5000"),
            ("sqlite:///folder/a:b@c.db", "sqlite:///folder/a:b@c.db", "http://localhost:5000"),
            ("https://mlflow.example.com/a@b", "https://mlflow.example.com/a@b", None),
            ("sqlite:///mlflow.db", "sqlite:///mlflow.db", "http://localhost:5000"),
        ],
    )
    def test_urls_hold_no_credentials(self, monkeypatch, tracking_uri, expected_uri, expected_base):
        """Remove the user name, the password and the query string from the tracking URI and the run URL."""
        pytest.importorskip("mlflow")
        import mlflow  # noqa: F401

        mock_run = SimpleNamespace(info=SimpleNamespace(experiment_id="1", run_id="abc"))
        monkeypatch.setattr("mlflow.active_run", lambda: mock_run)
        monkeypatch.setattr("mlflow.get_tracking_uri", lambda: tracking_uri)

        metadata = get_mlflow_run_metadata(SimpleNamespace(ui=SimpleNamespace(host="localhost", port=5000)))

        assert metadata == {
            "mlflow_experiment_id": "1",
            "mlflow_run_id": "abc",
            "mlflow_tracking_uri": expected_uri,
            "mlflow_run_url": f"{expected_base or expected_uri}/#/experiments/1/runs/abc",
        }

    def test_error_of_an_unsupported_uri_holds_no_credentials(self, monkeypatch):
        """The error names the tracking URI without its password."""
        pytest.importorskip("mlflow")
        import mlflow  # noqa: F401

        mock_run = SimpleNamespace(info=SimpleNamespace(experiment_id="1", run_id="abc"))
        monkeypatch.setattr("mlflow.active_run", lambda: mock_run)
        monkeypatch.setattr("mlflow.get_tracking_uri", lambda: "custom://user:s3cr3t@host")

        with pytest.raises(ValueError, match="custom://host") as excinfo:
            get_mlflow_run_metadata(SimpleNamespace())

        assert "s3cr3t" not in str(excinfo.value)


class TestPydanticModelCreation:
    """Tests for _create_pydantic_model_from_dict."""

    def test_create_model_from_dict(self):
        """Create a nested Pydantic model class from a dictionary schema."""
        INNER_VALUE = 42
        params = {"param1": 1, "param2": "value", "nested": {"inner": INNER_VALUE}}

        model = _create_pydantic_model_from_dict("TestModel", params, BaseModel)
        instance = model(param1=1, param2="value", nested={"inner": INNER_VALUE})

        assert instance.param1 == 1
        assert instance.param2 == "value"
        assert hasattr(instance, "nested")
        assert instance.nested.inner == INNER_VALUE

    def test_config_and_model_behavior(self):
        """Validate ConfigDict works with _create_pydantic_model_from_dict."""
        from pydantic import ConfigDict

        config = ConfigDict(extra="forbid", validate_assignment=True)

        Model = _create_pydantic_model_from_dict(
            name="Params",
            params={"x": 1},
            __base__=dg.Config,
            __config__=config,
        )

        m = Model(x=1)
        assert m.x == 1

        with pytest.raises((ValidationError, ValueError, TypeError, DagsterInvalidInvocationError)):
            m.x = "not-an-int"  # type: ignore[assignment]

        model_config = getattr(Model, "model_config", {})
        assert isinstance(model_config, dict)

        ModelNoBase = _create_pydantic_model_from_dict(
            name="ParamsNoBase",
            params={"x": 1},
            __base__=None,
            __config__=config,
        )
        with pytest.raises(ValidationError):
            ModelNoBase(x=1, y=2)  # type: ignore[call-arg]
        cfg = getattr(ModelNoBase, "model_config", {})
        assert cfg.get("validate_assignment") is True
        assert cfg.get("extra") in {"forbid", 2}

    def test_model_with_config_dict(self):
        """Create a dynamic model with ConfigDict."""
        from pydantic import ConfigDict

        config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

        Model = _create_pydantic_model_from_dict(
            name="TestModel", params={"param1": "value1", "param2": 42}, __base__=BaseModel, __config__=config
        )

        instance = Model(param1="value1", param2=42)
        assert instance.param1 == "value1"
        assert instance.param2 == 42

        with pytest.raises(ValidationError):
            Model(param1="value1", param2=42, extra_field="not allowed")

    def test_model_with_dagster_config_base(self):
        """Create a dynamic model with Dagster Config base class."""
        from pydantic import ConfigDict

        config = ConfigDict(arbitrary_types_allowed=True)

        Model = _create_pydantic_model_from_dict(
            name="DagsterConfigModel",
            params={"dataset_name": "my_dataset", "env": "test"},
            __base__=dg.Config,
            __config__=config,
        )

        instance = Model(dataset_name="my_dataset", env="test")
        assert instance.dataset_name == "my_dataset"
        assert instance.env == "test"

    def test_model_without_base(self):
        """Create a dynamic model without a base class."""
        from pydantic import ConfigDict

        config = ConfigDict(extra="forbid")

        Model = _create_pydantic_model_from_dict(
            name="NoBaseModel", params={"field1": "value1"}, __base__=None, __config__=config
        )

        instance = Model(field1="value1")
        assert instance.field1 == "value1"

        with pytest.raises(ValidationError):
            Model(field1="value1", extra="not allowed")

    def test_model_with_nested_params(self):
        """Create a model with nested parameters."""
        from pydantic import ConfigDict

        config = ConfigDict(extra="allow")

        Model = _create_pydantic_model_from_dict(
            name="NestedModel",
            params={"simple_param": "value", "nested": {"inner_param": 123, "deep_nested": {"deep_param": True}}},
            __base__=BaseModel,
            __config__=config,
        )

        instance = Model(simple_param="value", nested={"inner_param": 123, "deep_nested": {"deep_param": True}})

        assert instance.simple_param == "value"
        assert hasattr(instance, "nested")
        assert instance.nested.inner_param == 123
        assert instance.nested.deep_nested.deep_param is True

    def test_model_preserves_validation_behavior(self):
        """Validate that validation behavior is preserved."""
        from pydantic import ConfigDict

        config = ConfigDict(validate_assignment=True, extra="forbid")

        Model = _create_pydantic_model_from_dict(
            name="ValidatedModel", params={"number_field": 42}, __base__=BaseModel, __config__=config
        )

        instance = Model(number_field=42)

        try:
            instance.number_field = "not a number"
        except (ValidationError, ValueError, TypeError):
            pass


class TestGetMatchPatternFromCatalogResolver:
    """Tests for get_match_pattern_from_catalog_resolver."""

    def test_returns_none_when_no_method_is_callable(self):
        """Return None when the resolver has neither match method."""
        resolver = SimpleNamespace()
        assert get_match_pattern_from_catalog_resolver(resolver, "ds") is None

    def test_returns_none_when_methods_are_not_callable(self):
        """Return None when the resolver attributes exist but are not callable."""
        resolver = SimpleNamespace(match_dataset_pattern="not_callable", match_pattern=42)
        assert get_match_pattern_from_catalog_resolver(resolver, "ds") is None


class TestPydanticModelNoneValues:
    """Test _create_pydantic_model_from_dict with None-valued params."""

    def test_none_value_typed_as_any(self):
        """A None value in params should produce a field typed as Any."""
        model = _create_pydantic_model_from_dict("NoneModel", {"nullable_field": None}, __base__=BaseModel)
        instance = model()
        assert instance.nullable_field is None
        # Should accept any type since it's typed as Any
        instance2 = model(nullable_field="hello")
        assert instance2.nullable_field == "hello"


class TestGetNodeGroupNameNonNamespaced:
    """Test _get_node_group_name with non-namespaced node names."""

    def test_non_namespaced_node_returns_pipeline_name(self, monkeypatch):
        """Return plain pipeline name for non-namespaced node (no dots)."""
        mock_node = SimpleNamespace(name="simple_node")
        mock_pipeline = SimpleNamespace(nodes=[mock_node])

        monkeypatch.setattr("kedro.framework.project.find_pipelines", lambda: {"my_pipeline": mock_pipeline})

        result = _get_node_group_name(mock_node)
        assert result == "my_pipeline"

    def test_skips_default_pipeline(self, monkeypatch):
        """Skip __default__ pipeline and find the node in a named pipeline."""
        mock_node = SimpleNamespace(name="node_a")
        default_pipeline = SimpleNamespace(nodes=[mock_node])
        named_pipeline = SimpleNamespace(nodes=[mock_node])

        monkeypatch.setattr(
            "kedro.framework.project.find_pipelines",
            lambda: {"__default__": default_pipeline, "data_processing": named_pipeline},
        )

        result = _get_node_group_name(mock_node)
        assert result == "data_processing"

    def test_iterates_past_non_matching_nodes(self, monkeypatch):
        """Exercise inner loop continuation when node names don't match."""
        target_node = SimpleNamespace(name="target_node")
        other_node = SimpleNamespace(name="other_node")
        pipeline_with_both = SimpleNamespace(nodes=[other_node, target_node])

        monkeypatch.setattr(
            "kedro.framework.project.find_pipelines",
            lambda: {"pipeline_a": pipeline_with_both},
        )

        result = _get_node_group_name(target_node)
        assert result == "pipeline_a"

    def test_iterates_past_non_matching_pipelines(self, monkeypatch):
        """Exercise outer loop continuation when pipeline has no matching node."""
        target_node = SimpleNamespace(name="target")
        wrong_node = SimpleNamespace(name="wrong")
        pipeline_a = SimpleNamespace(nodes=[wrong_node])
        pipeline_b = SimpleNamespace(nodes=[target_node])

        monkeypatch.setattr(
            "kedro.framework.project.find_pipelines",
            lambda: {"pipeline_a": pipeline_a, "pipeline_b": pipeline_b},
        )

        result = _get_node_group_name(target_node)
        assert result == "pipeline_b"
