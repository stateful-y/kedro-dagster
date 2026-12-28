---
template: api-index.html
---

# API Reference

Complete API reference for all Kedro-Dagster classes and functions. Use the search box to filter, or click any name to see full documentation.

The API is organized by module:

- **Translators** (`translator`, `catalog`, `nodes`, `pipelines`, `kedro`): convert Kedro projects into Dagster definitions
- **Execution** (`execution`): fire Kedro pipeline hooks from the Dagster executor (`with_kedro_hooks`) and around in-process runs (`execute_in_process`, `materialize`), with the Kedro data of the code location (`KedroRuns`)
- **Creators** (`dagster`): build Dagster executors, schedules, and loggers from configuration
- **Datasets** (`datasets`): custom dataset types for Dagster partitions and Nothing-typed assets
- **Configuration** (`config`): Pydantic models for `dagster.yml` sections (jobs, executors, schedules, loggers, partition parameters, range runs, memory storage)
- **Logging** (`logging`): unified Kedro/Dagster logger and formatters
- **CLI** (`cli`): `kedro dagster` command implementations
- **Utilities** (`utils`): naming, formatting, and helper functions used internally

<!-- API_TABLE -->
