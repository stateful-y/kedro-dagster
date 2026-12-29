# mypy: ignore-errors

import traceback

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from kedro_dagster.config import (
    EXECUTOR_MAP,
    CeleryDockerExecutorOptions,
    CeleryExecutorOptions,
    CeleryK8sJobExecutorOptions,
    DaskExecutorOptions,
    DockerExecutorOptions,
    InProcessExecutorOptions,
    JobOptions,
    K8sJobExecutorOptions,
    KedroDagsterConfig,
    LoggerOptions,
    MultiprocessExecutorOptions,
    PartitionParamsOptions,
    PipelineOptions,
    RangeRunsOptions,
    ScheduleOptions,
)


def test_schedule_options_happy_path():
    """ScheduleOptions accepts minimal fields and optional metadata/timezone."""
    s = ScheduleOptions(cron_schedule="*/5 * * * *", description="every 5m")
    assert s.cron_schedule.startswith("*/5")
    assert s.execution_timezone is None
    assert s.metadata is None


def test_pipeline_options_forbid_extra_and_defaults():
    """PipelineOptions defaults to None for filters and forbids unknown fields."""
    p = PipelineOptions()
    assert p.pipeline_name == "__default__"
    assert p.from_nodes is None
    assert p.to_nodes is None
    assert p.node_names is None
    assert p.from_inputs is None
    assert p.to_outputs is None
    assert p.tags is None
    assert p.node_namespaces is None

    with pytest.raises(ValidationError):
        PipelineOptions(unknown="x")


def test_pipeline_options_node_namespaces_list_shape():
    """For Kedro >= 1.0, node_namespaces accepts and exposes list[str]; alias property matches."""
    p = PipelineOptions(node_namespaces=["ns1", "ns2"])
    assert p.node_namespaces == ["ns1", "ns2"]


def test_job_options_requires_pipeline_and_forbid_extra():
    """JobOptions require a PipelineOptions instance and reject extra fields."""
    with pytest.raises(ValidationError):
        JobOptions()

    job = JobOptions(pipeline=PipelineOptions())
    assert isinstance(job.pipeline, PipelineOptions)

    with pytest.raises(ValidationError):
        JobOptions(pipeline=PipelineOptions(), extra_field=1)


def test_inprocess_and_multiprocess_executor_defaults():
    """Executor option defaults include retries for in_process and max_concurrent for multiprocess."""
    inproc = InProcessExecutorOptions()
    # default retries enabled structure
    assert hasattr(inproc.retries, "enabled") or hasattr(inproc.retries, "disabled")

    multi = MultiprocessExecutorOptions()
    assert multi.max_concurrent == 1


def test_docker_executor_defaults_and_mutability():
    """DockerExecutorOptions default to empty lists and optional container kwargs."""
    d = DockerExecutorOptions()
    assert d.env_vars == []
    assert d.networks == []
    assert d.container_kwargs is None


def test_k8s_executor_defaults_subset():
    """K8sJobExecutorOptions default namespace, labels, volumes, and metadata shape."""
    k = K8sJobExecutorOptions()
    assert k.job_namespace == "dagster"
    assert isinstance(k.step_k8s_config.job_metadata, dict)
    assert k.labels == {}
    assert k.volumes == []


@pytest.mark.parametrize("executor_key", sorted(EXECUTOR_MAP))
def test_every_registered_executor_parses_from_config(executor_key):
    """Every EXECUTOR_MAP entry is declarable in dagster.yml and yields its option model."""
    cfg = KedroDagsterConfig(executors={"e": {executor_key: {}}})

    assert isinstance(cfg.executors["e"], EXECUTOR_MAP[executor_key].options)


def test_kedrodagster_config_parses_executors_map_happy_path():
    """KedroDagsterConfig parses an executors mapping into strongly-typed option classes."""
    cfg = KedroDagsterConfig(
        executors={
            "local": {"in_process": {}},
            "multi": {"multiprocess": {"max_concurrent": 3}},
            "dock": {"docker_executor": {"image": "alpine"}},
            "k8s": {"k8s_job_executor": {"job_namespace": "prod"}},
            "dask": {"dask_executor": {}},
            "celery": {"celery_executor": {"broker": "redis://localhost:6379"}},
            "celery_dock": {"celery_docker_executor": {"image": "alpine"}},
            "celery_k8s": {"celery_k8s_job_executor": {"job_namespace": "prod"}},
        }
    )

    assert isinstance(cfg.executors, dict)
    assert isinstance(cfg.executors["local"], InProcessExecutorOptions)
    assert isinstance(cfg.executors["multi"], MultiprocessExecutorOptions)
    MAX_CONCURRENCY = 3
    assert cfg.executors["multi"].max_concurrent == MAX_CONCURRENCY
    assert isinstance(cfg.executors["dock"], DockerExecutorOptions)
    assert isinstance(cfg.executors["k8s"], K8sJobExecutorOptions)
    assert isinstance(cfg.executors["dask"], DaskExecutorOptions)
    assert isinstance(cfg.executors["celery"], CeleryExecutorOptions)
    assert isinstance(cfg.executors["celery_dock"], CeleryDockerExecutorOptions)
    assert isinstance(cfg.executors["celery_k8s"], CeleryK8sJobExecutorOptions)


def test_kedrodagster_config_unknown_executor_raises():
    """Unknown executor identifiers result in a ValueError listing the valid YAML keys."""
    with pytest.raises(ValidationError) as exc_info:
        KedroDagsterConfig(executors={"weird": {"unknown": {}}})

    message = str(exc_info.value)
    assert "does not declare a known executor type" in message
    assert "docker_executor" in message


def test_kedrodagster_config_documented_doc_keys_rejected():
    """The suffix-free keys the docs once used are not valid; only EXECUTOR_MAP keys are."""
    for stale_key in ("dask", "celery", "celery_docker", "celery_k8s", "k8s_job"):
        assert stale_key not in EXECUTOR_MAP
        with pytest.raises(ValidationError):
            KedroDagsterConfig(executors={"e": {stale_key: {}}})


def test_kedrodagster_config_empty_executor_entry_raises():
    """An executor entry declaring no executor type is rejected."""
    with pytest.raises(ValidationError) as exc_info:
        KedroDagsterConfig(executors={"e": {}})

    assert "does not declare a known executor type" in str(exc_info.value)


def test_kedrodagster_config_multiple_executor_types_raises():
    """An executor entry declaring more than one executor type is rejected."""
    with pytest.raises(ValidationError) as exc_info:
        KedroDagsterConfig(executors={"e": {"in_process": {}, "multiprocess": {}}})

    message = str(exc_info.value)
    assert "more than one executor type" in message
    assert "in_process" in message
    assert "multiprocess" in message


def test_kedrodagster_config_non_mapping_executor_raises():
    """An executor entry that is not a mapping is rejected rather than substring-matched."""
    with pytest.raises(ValidationError) as exc_info:
        KedroDagsterConfig(executors={"e": "in_process"})

    assert "must be a mapping" in str(exc_info.value)


@pytest.mark.parametrize("executor_key", sorted(EXECUTOR_MAP))
def test_executor_options_reject_unknown_fields(executor_key):
    """Executor option models forbid unknown fields instead of silently dropping them."""
    with pytest.raises(ValidationError):
        KedroDagsterConfig(executors={"e": {executor_key: {"definitely_not_a_field": "x"}}})


def test_docker_executor_container_kwargs_remain_open_ended():
    """extra="forbid" governs sibling fields, never the contents of container_kwargs."""
    cfg = KedroDagsterConfig(
        executors={"dock": {"docker_executor": {"container_kwargs": {"mem_limit": "2g", "labels": {"a": "b"}}}}}
    )

    assert cfg.executors["dock"].container_kwargs == {"mem_limit": "2g", "labels": {"a": "b"}}


def test_logger_options_minimal_config():
    """LoggerOptions accepts minimal configuration without any required fields."""
    logger_opts = LoggerOptions()

    assert logger_opts.log_level == "INFO"  # default
    assert len(logger_opts.handlers) == 0
    assert len(logger_opts.formatters) == 0
    assert len(logger_opts.filters) == 0


def test_logger_options_normalize_log_level_validation():
    """All log level normalization & validation scenarios (normalize_log_level validator)."""
    # Valid normalization (case-insensitive)
    normalization_cases = [
        ("info", "INFO"),
        ("DEBUG", "DEBUG"),
        ("Warning", "WARNING"),
        ("error", "ERROR"),
        ("Critical", "CRITICAL"),
        ("notset", "NOTSET"),
    ]
    for raw, expected in normalization_cases:
        assert LoggerOptions(log_level=raw).log_level == expected

    # Whitespace handling
    whitespace_cases = [" info ", "\tDEBUG\t", "  ERROR  ", "\n INFO \n"]
    for raw in whitespace_cases:
        cleaned = LoggerOptions(log_level=raw).log_level
        assert cleaned in {"INFO", "DEBUG", "ERROR"}

    # Invalid values (string type but not a valid level or empty)
    for invalid in ["INVALID", "trace", "VERBOSE", ""]:
        with pytest.raises(ValidationError, match="Invalid log level"):
            LoggerOptions(log_level=invalid)

    # Non-string type
    with pytest.raises(ValidationError, match="Log level must be a string"):
        KedroDagsterConfig(
            loggers={
                "bad": LoggerOptions(
                    log_level=123,
                )
            }
        )

    # Invalid value via KedroDagsterConfig container to ensure same behavior
    with pytest.raises(ValidationError, match="Invalid log level"):
        KedroDagsterConfig(
            loggers={
                "bad": LoggerOptions(
                    log_level="VERBOSE",
                )
            }
        )


def test_logger_options_validate_handlers():
    """All handler validation scenarios (validate_handlers)."""
    # Happy path
    assert (
        len(
            LoggerOptions(
                handlers=[{"class": "logging.StreamHandler", "level": "INFO"}],
            ).handlers
        )
        == 1
    )

    # Missing 'class'
    with pytest.raises(ValidationError, match="must specify a 'class' field"):
        LoggerOptions(handlers=[{"level": "INFO"}])

    # Non-string class
    with pytest.raises(ValidationError, match="must be a string"):
        LoggerOptions(handlers=[{"class": 123}])

    # Not a dictionary entry
    with pytest.raises(
        ValidationError,
        match=r"Input should be a valid dictionary",
    ):
        KedroDagsterConfig(
            loggers={
                "bad": LoggerOptions(
                    handlers=["not-a-dict"],
                )
            }
        )

    # No handlers is empty list
    assert len(LoggerOptions().handlers) == 0


def test_logger_options_validate_formatters():
    """All formatter validation scenarios (validate_formatters)."""
    # Valid: has 'format'
    fmt_cfg = LoggerOptions(formatters={"simple": {"format": "%(msg)s"}})
    assert "simple" in fmt_cfg.formatters

    # Valid: has '()'
    custom_fmt = LoggerOptions(formatters={"colored": {"()": "coloredlogs.ColoredFormatter"}})
    assert "colored" in custom_fmt.formatters

    # Invalid: missing both keys
    with pytest.raises(ValidationError, match=r"must specify either 'format' field or '\(\)'"):
        KedroDagsterConfig(loggers={"bad": LoggerOptions(formatters={"bad": {"other": "v"}})})

    # Not a dict value
    with pytest.raises(ValidationError, match=r"Input should be a valid dictionary"):
        LoggerOptions(formatters={"bad": "not_a_dict"})

    # Non-string 'format'
    with pytest.raises(ValidationError, match=r"'format' must be a string"):
        LoggerOptions(formatters={"bad": {"format": 123}})

    # Non-string '()'
    with pytest.raises(ValidationError, match=r"'\(\)' must be a string import path"):
        LoggerOptions(formatters={"bad": {"()": 123}})

    # No formatters is empty dict
    assert len(LoggerOptions().formatters) == 0


def test_logger_options_validate_filters():
    """All filter validation scenarios (validate_filters)."""
    # Valid
    f_cfg = LoggerOptions(filters={"level": {"()": "logging.Filter"}})
    assert "level" in f_cfg.filters

    # Valid using class + params
    f_cfg2 = LoggerOptions(
        filters={"by_class": {"class": "logging.Filter", "params": {"name": "my.app"}}},
    )
    assert "by_class" in f_cfg2.filters

    # Not a dict
    with pytest.raises(ValidationError, match=r"Input should be a valid dictionary"):
        LoggerOptions(filters={"bad": "not_a_dict"})

    # Missing both '()' and 'class'
    with pytest.raises(ValidationError, match=r"must specify either '\(\)'.* or 'class'"):
        LoggerOptions(filters={"bad": {"name": "no-type"}})

    # Non-string '()'
    with pytest.raises(ValidationError, match=r"'\(\)' must be a string import path"):
        LoggerOptions(filters={"bad": {"()": 123}})

    # Non-string 'class'
    with pytest.raises(ValidationError, match=r"class must be a string"):
        LoggerOptions(filters={"bad": {"class": 123}})

    # No filters is empty dict
    assert len(LoggerOptions().filters) == 0


def test_logger_options_validate_references():
    """All cross-reference validation scenarios (validate_references)."""
    # Valid cross references
    valid = LoggerOptions(
        handlers=[{"class": "logging.StreamHandler", "formatter": "detailed", "filters": ["level_filter"]}],
        formatters={"detailed": {"format": "%(asctime)s - %(levelname)s - %(message)s"}},
        filters={"level_filter": {"()": "logging.Filter"}},
    )
    assert valid.log_level == "INFO"  # Check default value instead

    # Unknown formatter
    with pytest.raises(ValidationError, match="references unknown formatter 'unknown_formatter'"):
        LoggerOptions(
            handlers=[{"class": "logging.StreamHandler", "formatter": "unknown_formatter"}],
            formatters={"existing": {"format": "%(message)s"}},
        )

    # Unknown filter
    with pytest.raises(ValidationError, match="references unknown filter 'unknown_filter'"):
        LoggerOptions(
            handlers=[{"class": "logging.StreamHandler", "filters": ["unknown_filter"]}],
            filters={"existing": {"()": "logging.Filter"}},
        )


def test_logger_options_complex_valid_configuration():
    """LoggerOptions handles complex but valid configurations."""
    complex_config = LoggerOptions(
        log_level="debug",  # lowercase, should be normalized
        handlers=[
            {"class": "logging.StreamHandler", "level": "INFO", "formatter": "colored", "filters": ["level_filter"]},
            {"class": "logging.FileHandler", "filename": "/tmp/app.log", "level": "ERROR", "formatter": "detailed"},
        ],
        formatters={
            "colored": {"()": "coloredlogs.ColoredFormatter", "fmt": "%(asctime)s - %(levelname)s - %(message)s"},
            "detailed": {"format": "%(asctime)s [%(process)d] %(name)s %(levelname)s: %(message)s"},
        },
        filters={"level_filter": {"()": "logging.Filter", "name": "my.application"}},
    )

    assert complex_config.log_level == "DEBUG"  # normalized to uppercase

    # Check expected counts
    EXPECTED_HANDLERS = 2
    EXPECTED_FORMATTERS = 2
    EXPECTED_FILTERS = 1
    assert len(complex_config.handlers) == EXPECTED_HANDLERS
    assert len(complex_config.formatters) == EXPECTED_FORMATTERS
    assert len(complex_config.filters) == EXPECTED_FILTERS

    # Verify handler references are valid
    assert complex_config.handlers[0]["formatter"] == "colored"
    assert complex_config.handlers[1]["formatter"] == "detailed"
    assert "level_filter" in complex_config.handlers[0]["filters"]


def test_logger_options_forbid_extra_fields():
    """LoggerOptions should forbid extra fields due to Pydantic strict config."""
    with pytest.raises(ValidationError) as exc_info:
        LoggerOptions(log_level="INFO", unknown_field="should_fail")
    # Check that extra inputs are not permitted
    assert "Extra inputs are not permitted" in str(exc_info.value)


def test_pipeline_options_config_compatibility():
    """PipelineOptions should work with version-aware Pydantic config."""
    # Should work without errors regardless of Pydantic version
    options = PipelineOptions(pipeline_name="test", tags=["tag1"])
    assert options.pipeline_name == "test"
    assert options.tags == ["tag1"]

    # Should still forbid extra fields
    with pytest.raises(ValidationError):
        PipelineOptions(unknown_field="should_fail")


def test_job_options_config_compatibility():
    """JobOptions should work with version-aware Pydantic config."""
    pipeline_opts = PipelineOptions()
    job_opts = JobOptions(pipeline=pipeline_opts)
    assert isinstance(job_opts.pipeline, PipelineOptions)

    # Should still forbid extra fields
    with pytest.raises(ValidationError):
        JobOptions(pipeline=pipeline_opts, unknown_field="should_fail")


def test_kedro_dagster_config_compatibility():
    """KedroDagsterConfig should work with version-aware Pydantic config."""
    config = KedroDagsterConfig(executors={"local": {"in_process": {}}}, loggers={"test": LoggerOptions()})
    assert config.executors is not None
    assert config.loggers is not None

    # Should still forbid extra fields and validate assignment
    with pytest.raises(ValidationError):
        KedroDagsterConfig(unknown_field="should_fail")


def test_logger_options_config_compatibility():
    """LoggerOptions should work with version-aware Pydantic config."""
    logger = LoggerOptions(
        log_level="DEBUG",
        handlers=[{"class": "logging.StreamHandler"}],
        formatters={"simple": {"format": "%(message)s"}},
    )
    assert logger.log_level == "DEBUG"
    assert len(logger.handlers) == 1

    # Should still forbid extra fields
    with pytest.raises(ValidationError):
        LoggerOptions(unknown_field="should_fail")


def test_existing_pydantic_models_still_work():
    """Ensure that existing Pydantic model usage patterns still work."""
    # Test basic model creation
    options = PipelineOptions()
    assert options.pipeline_name == "__default__"

    # Test validation still works
    with pytest.raises(ValidationError):
        PipelineOptions(invalid_field="value")

    # Test nested models still work
    job = JobOptions(pipeline=options)
    assert job.pipeline == options


def test_config_dict_behavior_consistent():
    """Test that config behavior is consistent with ConfigDict."""
    from pydantic import ConfigDict

    config1 = ConfigDict(extra="forbid")
    config2 = ConfigDict(extra="allow")

    # Both should be valid config objects
    assert config1 is not None
    assert config2 is not None

    # They should be different (different extra behavior)
    assert config1 is not config2


_identifier = st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,20}", fullmatch=True)
_optional_str_list = st.none() | st.lists(_identifier, max_size=3)


class TestPipelineOptionsHypothesis:
    """Property-based tests for PipelineOptions."""

    @given(
        instance=st.builds(
            PipelineOptions,
            pipeline_name=_identifier,
            from_nodes=_optional_str_list,
            to_nodes=_optional_str_list,
            node_names=_optional_str_list,
            from_inputs=_optional_str_list,
            to_outputs=_optional_str_list,
            node_namespaces=_optional_str_list,
            tags=_optional_str_list,
        )
    )
    @settings(max_examples=20)
    def test_roundtrip(self, instance: PipelineOptions):
        """Serialization roundtrip preserves all fields."""
        dumped = instance.model_dump()
        restored = PipelineOptions.model_validate(dumped)
        assert restored == instance


class TestScheduleOptionsHypothesis:
    """Property-based tests for ScheduleOptions."""

    @given(
        instance=st.builds(
            ScheduleOptions,
            cron_schedule=st.just("*/5 * * * *"),
            execution_timezone=st.none() | st.just("UTC"),
            description=st.none() | st.text(min_size=1, max_size=50),
            metadata=st.none() | st.fixed_dictionaries({"owner": st.text(min_size=1, max_size=20)}),
        )
    )
    @settings(max_examples=20)
    def test_roundtrip(self, instance: ScheduleOptions):
        """Serialization roundtrip preserves all fields."""
        dumped = instance.model_dump()
        restored = ScheduleOptions.model_validate(dumped)
        assert restored == instance


class TestJobOptionsHypothesis:
    """Property-based tests for JobOptions."""

    @given(
        instance=st.builds(
            JobOptions,
            pipeline=st.builds(PipelineOptions),
            executor=st.none(),
            schedule=st.none(),
        )
    )
    @settings(max_examples=20)
    def test_roundtrip(self, instance: JobOptions):
        """Serialization roundtrip preserves all fields."""
        dumped = instance.model_dump()
        restored = JobOptions.model_validate(dumped)
        assert restored == instance


class TestLoggerOptionsHypothesis:
    """Property-based tests for LoggerOptions."""

    @given(
        instance=st.builds(
            LoggerOptions,
            log_level=st.sampled_from(["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]),
        )
    )
    @settings(max_examples=20)
    def test_roundtrip(self, instance: LoggerOptions):
        """Serialization roundtrip preserves all fields."""
        dumped = instance.model_dump()
        restored = LoggerOptions.model_validate(dumped)
        assert restored == instance


class TestInProcessExecutorOptionsHypothesis:
    """Property-based tests for InProcessExecutorOptions."""

    @given(instance=st.builds(InProcessExecutorOptions))
    @settings(max_examples=20)
    def test_roundtrip(self, instance: InProcessExecutorOptions):
        """Serialization roundtrip preserves all fields."""
        dumped = instance.model_dump()
        restored = InProcessExecutorOptions.model_validate(dumped)
        assert restored == instance


class TestMultiprocessExecutorOptionsHypothesis:
    """Property-based tests for MultiprocessExecutorOptions."""

    @given(
        instance=st.builds(
            MultiprocessExecutorOptions,
            max_concurrent=st.integers(min_value=1, max_value=16),
        )
    )
    @settings(max_examples=20)
    def test_roundtrip(self, instance: MultiprocessExecutorOptions):
        """Serialization roundtrip preserves all fields."""
        dumped = instance.model_dump()
        restored = MultiprocessExecutorOptions.model_validate(dumped)
        assert restored == instance


class TestKedroDagsterConfigHypothesis:
    """Property-based tests for KedroDagsterConfig."""

    @given(
        instance=st.builds(
            KedroDagsterConfig,
            jobs=st.just({"__default__": JobOptions(pipeline=PipelineOptions())}),
            executors=st.just(None),
        )
    )
    @settings(max_examples=20)
    def test_roundtrip(self, instance: KedroDagsterConfig):
        """Serialization roundtrip preserves all fields."""
        dumped = instance.model_dump()
        restored = KedroDagsterConfig.model_validate(dumped)
        assert restored == instance


class TestPartitionParams:
    """Task 6.1: the names of the partition parameters, one set for the project."""

    def test_default_names(self):
        assert KedroDagsterConfig().partition_params is None
        assert PartitionParamsOptions().names == ("partition_key", "partition_start", "partition_end")

    def test_renamed_key(self):
        config = KedroDagsterConfig(partition_params={"key": "run_date"})
        assert config.partition_params.names == ("run_date", "partition_start", "partition_end")

    @pytest.mark.parametrize(
        ("partition_params", "message"),
        [
            ({"key": "partition_start"}, "partition_params.key and partition_params.start are both 'partition_start'"),
            ({"key": "partition_end"}, "partition_params.key and partition_params.end are both 'partition_end'"),
            ({"start": "partition_end"}, "partition_params.start and partition_params.end are both 'partition_end'"),
        ],
    )
    def test_two_equal_names_are_rejected(self, partition_params, message):
        with pytest.raises(ValidationError) as excinfo:
            KedroDagsterConfig(partition_params=partition_params)
        assert message in str(excinfo.value)

    @pytest.mark.parametrize("field", ["key", "start", "end"])
    def test_empty_name_is_rejected(self, field):
        with pytest.raises(ValidationError) as excinfo:
            KedroDagsterConfig(partition_params={field: ""})
        assert f"partition_params.{field}" in str(excinfo.value)

    def test_misspelled_field_is_rejected(self):
        with pytest.raises(ValidationError) as excinfo:
            KedroDagsterConfig(partition_params={"kye": "run_date"})
        assert "kye" in str(excinfo.value)

    def test_job_entry_has_no_partition_params(self):
        with pytest.raises(ValidationError) as excinfo:
            JobOptions(pipeline={"pipeline_name": "__default__"}, partition_params={"key": "run_date"})
        assert "partition_params" in str(excinfo.value)


class TestRangeRuns:
    """Task 11.1: the `range_runs` block of `dagster.yml`."""

    def test_no_block(self):
        assert KedroDagsterConfig().range_runs is None
        assert RangeRunsOptions() == RangeRunsOptions(max_keys_per_run=31, nodes={})

    def test_project_default_and_node_value(self):
        config = KedroDagsterConfig(
            range_runs={"max_keys_per_run": 14, "nodes": {"eu.load_sales": {"max_keys_per_run": 60}}}
        )
        assert config.range_runs.max_keys_per_run == 14
        assert config.range_runs.nodes["eu.load_sales"].max_keys_per_run == 60

    @pytest.mark.parametrize(
        ("block", "location"),
        [
            ({"max_keys_per_run": 0}, "range_runs.max_keys_per_run"),
            ({"max_keys_per_run": "7"}, "range_runs.max_keys_per_run"),
            ({"nodes": {"load_sales": {"max_keys_per_run": -1}}}, "range_runs.nodes.load_sales.max_keys_per_run"),
        ],
        ids=["zero", "string", "negative-node-value"],
    )
    def test_value_that_is_not_a_positive_integer_is_rejected(self, block, location):
        with pytest.raises(ValidationError) as excinfo:
            KedroDagsterConfig(range_runs=block)
        assert location in str(excinfo.value)

    @pytest.mark.parametrize(
        ("block", "location"),
        [
            ({"max_key_per_run": 7}, "range_runs.max_key_per_run"),
            ({"nodes": {"load_sales": {"max_key_per_run": 7}}}, "range_runs.nodes.load_sales.max_key_per_run"),
        ],
        ids=["block", "node-entry"],
    )
    def test_misspelled_field_is_rejected(self, block, location):
        with pytest.raises(ValidationError) as excinfo:
            KedroDagsterConfig(range_runs=block)
        assert location in str(excinfo.value)


class TestScheduleOffsets:
    """Task 8.1: the cron expression is optional, and the offset fields are checked by name."""

    def test_offset_fields_without_cron(self):
        schedule = ScheduleOptions(hour_of_day=2, minute_of_hour=30)
        assert schedule.cron_schedule is None
        assert (schedule.minute_of_hour, schedule.hour_of_day, schedule.day_of_week, schedule.day_of_month) == (
            30,
            2,
            None,
            None,
        )

    def test_misspelled_offset_field_is_rejected(self):
        with pytest.raises(ValidationError) as excinfo:
            KedroDagsterConfig.model_validate({"schedules": {"nightly": {"hour_of_dy": 2}}})
        assert "hour_of_dy" in str(excinfo.value)

    @pytest.mark.parametrize("day", [1, 28])
    def test_day_of_month_that_every_month_has(self, day):
        assert ScheduleOptions(day_of_month=day).day_of_month == day

    @pytest.mark.parametrize("day", [0, 29, 31])
    def test_day_of_month_outside_1_to_28_is_rejected(self, day):
        with pytest.raises(ValidationError) as excinfo:
            KedroDagsterConfig.model_validate({"schedules": {"closing": {"day_of_month": day}}})
        assert "schedules.closing.day_of_month" in str(excinfo.value)
        assert "a day from 1 to 28" in str(excinfo.value)

    def test_day_of_month_of_a_wrong_type_is_rejected(self):
        with pytest.raises(ValidationError, match="valid integer"):
            ScheduleOptions(day_of_month="last")


class TestErrorsHideRejectedValues:
    """An error names the field and the reason, and does not repeat the value of a type error or an unknown key."""

    @pytest.mark.parametrize(
        ("block", "location"),
        [
            pytest.param(
                {"memory_storage": {"base_path": "s3://bucket/tmp", "credentials": {"secret": "s3cr3t"}}},
                "memory_storage.credentials",
                id="inline-credentials",
            ),
            pytest.param({"memory_storage": {"secret": "s3cr3t"}}, "memory_storage.secret", id="unknown-key"),
            pytest.param(
                {"schedules": {"nightly": {"hour_of_day": "s3cr3t"}}}, "schedules.nightly.hour_of_day", id="schedule"
            ),
            pytest.param(
                {"jobs": {"sales": {"pipeline": {}, "schedule": {"hour_of_day": "s3cr3t"}}}},
                "hour_of_day",
                id="inline-schedule",
            ),
            pytest.param(
                {"executors": {"docker": {"docker_executor": {"registry": "s3cr3t"}}}}, "registry", id="executor"
            ),
        ],
    )
    def test_error_text(self, block, location):
        with pytest.raises(ValidationError) as excinfo:
            KedroDagsterConfig.model_validate(block)
        text = "".join(traceback.format_exception(excinfo.value))
        assert location in text
        assert "s3cr3t" not in text
