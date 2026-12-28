# mypy: ignore-errors

"""Run Dagster backfills to completion inside a test.

A backfill is launched the way the UI launches it, through the GraphQL mutation
`launchPartitionBackfill`, and the backfill daemon's iteration then runs in the test
process until the backfill is done. The instance uses a synchronous run launcher, so
each run requested by the daemon executes before the iteration returns.

The calls into Dagster's private code are in this module only:
`create_test_daemon_workspace_context`, the in-process workspace load target, and
`execute_backfill_iteration`. `tests/conftest.py` exposes `BackfillRunner` as the
fixture `backfill`. Tests that use it are marked `integration`.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

import dagster as dg
from dagster._core.execution.backfill import BulkActionStatus
from dagster._core.test_utils import create_test_daemon_workspace_context
from dagster._core.types.loadable_target_origin import LoadableTargetOrigin
from dagster._core.workspace.load_target import InProcessWorkspaceLoadTarget
from dagster._daemon.backfill import execute_backfill_iteration
from dagster_graphql.test.utils import execute_dagster_graphql

# The one switch per Dagster version: the origin class moved after Dagster 1.10.
if tuple(int(part) for part in dg.__version__.split(".")[:2]) >= (1, 11):
    from dagster._core.remote_origin import InProcessCodeLocationOrigin
else:
    from dagster._core.remote_representation.origin import InProcessCodeLocationOrigin

LOCATION_NAME = "kedro_dagster_test_location"
REPOSITORY_NAME = "__repository__"
BACKFILL_TAG = "dagster/backfill"

# The default run coordinator launches each run when it is submitted. The test instance
# otherwise queues runs, which only the run queue daemon would launch.
SYNC_RUN_LAUNCHER = {
    "run_coordinator": {
        "module": "dagster._core.run_coordinator.default_run_coordinator",
        "class": "DefaultRunCoordinator",
    },
    "run_launcher": {
        "module": "dagster._core.launcher.sync_in_memory_run_launcher",
        "class": "SyncInMemoryRunLauncher",
    },
}

LAUNCH_BACKFILL = """
mutation LaunchBackfill($backfillParams: LaunchBackfillParams!) {
  launchPartitionBackfill(backfillParams: $backfillParams) {
    __typename
    ... on LaunchBackfillSuccess { backfillId }
    ... on Error { message }
  }
}
"""

FINISHED_STATUSES = {
    BulkActionStatus.COMPLETED,
    BulkActionStatus.FAILED,
    BulkActionStatus.CANCELED,
    BulkActionStatus.COMPLETED_SUCCESS,
    BulkActionStatus.COMPLETED_FAILED,
}


class BackfillRunner:
    """Launch backfills on a temporary instance and run them until they finish.

    Parameters
    ----------
    instance : dagster.DagsterInstance
        Instance with a synchronous run launcher.
    """

    def __init__(self, instance: dg.DagsterInstance):
        self.instance = instance

    def run(
        self,
        defs_file: Path,
        partition_keys: Sequence[str],
        *,
        job_name: str | None = None,
        asset_keys: Sequence[dg.AssetKey | str] | None = None,
        tags: dict[str, str] | None = None,
        attribute: str = "defs",
        max_iterations: int = 50,
    ) -> list[dg.DagsterRun]:
        """Backfill a job or a selection of assets for the given keys.

        Parameters
        ----------
        defs_file : Path
            Python file that defines a `dagster.Definitions` object.
        partition_keys : Sequence[str]
            Keys to backfill.
        job_name : str or None
            Partitioned job to backfill. Exactly one of `job_name` and `asset_keys`
            is given.
        asset_keys : Sequence[AssetKey or str] or None
            Assets to backfill.
        tags : dict[str, str] or None
            Tags of the backfill, which Dagster copies to its runs.
        attribute : str
            Name of the `Definitions` object in `defs_file`.
        max_iterations : int
            Daemon iterations after which the backfill counts as stuck.

        Returns
        -------
        list[dagster.DagsterRun]
            The runs of the backfill, oldest first.
        """
        if (job_name is None) == (asset_keys is None):
            raise ValueError("Give exactly one of job_name and asset_keys.")

        params: dict = {"partitionNames": list(partition_keys)}
        if tags:
            params["tags"] = [{"key": key, "value": value} for key, value in tags.items()]
        if job_name is not None:
            params["selector"] = {
                "partitionSetName": f"{job_name}_partition_set",
                "repositorySelector": {"repositoryLocationName": LOCATION_NAME, "repositoryName": REPOSITORY_NAME},
            }
        else:
            params["assetSelection"] = [{"path": dg.AssetKey.from_coercible(key).path} for key in asset_keys]

        with self._workspace(defs_file, attribute) as workspace_process_context:
            result = execute_dagster_graphql(
                workspace_process_context.create_request_context(),
                LAUNCH_BACKFILL,
                variables={"backfillParams": params},
            )
            launched = result.data["launchPartitionBackfill"]
            if launched["__typename"] != "LaunchBackfillSuccess":
                raise RuntimeError(f"The backfill was not launched: {launched}")
            backfill_id = launched["backfillId"]

            logger = logging.getLogger("kedro_dagster_test_backfill")
            for _ in range(max_iterations):
                list(execute_backfill_iteration(workspace_process_context, logger))
                if self.instance.get_backfill(backfill_id).status in FINISHED_STATUSES:
                    break
            else:
                raise RuntimeError(f"Backfill {backfill_id} did not finish after {max_iterations} iterations.")

        runs = self.instance.get_runs(filters=dg.RunsFilter(tags={BACKFILL_TAG: backfill_id}))
        return sorted(runs, key=lambda run: self.instance.get_run_record_by_id(run.run_id).create_timestamp)

    @contextmanager
    def _workspace(self, defs_file: Path, attribute: str) -> Iterator:
        origin = InProcessCodeLocationOrigin(
            loadable_target_origin=LoadableTargetOrigin(
                executable_path=sys.executable,
                python_file=str(defs_file),
                attribute=attribute,
                working_directory=str(defs_file.parent),
            ),
            location_name=LOCATION_NAME,
        )
        with create_test_daemon_workspace_context(InProcessWorkspaceLoadTarget(origin), self.instance) as context:
            yield context
