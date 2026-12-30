"""Click CLI commands for the Kedro-Dagster plugin."""

import os
import subprocess
from logging import getLogger
from pathlib import Path
from typing import Any, Literal

import click
from dagster_dg_cli.cli import create_dg_cli

from kedro_dagster.cli.functions import list_job_patterns, resolve_job_patterns, scaffold_dagster_files
from kedro_dagster.utils import DAGSTER_VERSION, find_kedro_project

LOGGER = getLogger(__name__)


@click.group(name="Kedro-Dagster")
def commands() -> None:
    """Top-level Kedro-Dagster CLI group."""
    pass


@commands.group(name="dagster")
def dagster_commands() -> None:
    """Run project with Dagster."""
    pass


@dagster_commands.command()
@click.option(
    "--env",
    "-e",
    default="base",
    help="The name of the kedro environment where the 'dagster.yml' should be created. Default to 'local'",
)
@click.option(
    "--force",
    "-f",
    is_flag=True,
    default=False,
    help="Update the template without any checks.",
)
@click.option(
    "--silent",
    "-s",
    is_flag=True,
    default=False,
    help="Should message be logged when files are modified?",
)
def init(env: str, force: bool, silent: bool) -> None:
    """Scaffold or refresh Dagster integration files for the current Kedro project.

    Creates or updates the Dagster configuration and entry points so the project
    can be run from Dagster. Existing files are preserved unless ``--force`` is used.
    The Python package name is inferred from the Kedro project metadata.

    Created/updated templates:
    * ``conf/<env>/dagster.yml``: Dagster run parametrization for Kedro-Dagster.
    * ``src/<python_package>/definitions.py``: Dagster ``Definitions`` entry-point.
    * ``dg.toml``: Dagster ``dg`` CLI configuration (Dagster >= 1.10.6 only).

    Parameters
    ----------
    env : str
        Kedro environment under ``conf`` where ``dagster.yml`` is written. Defaults to ``"base"``.
    force : bool
        Overwrite existing files without prompting. Defaults to ``False``.
    silent : bool
        Suppress success messages for a quieter output. Defaults to ``False``.

    Examples
    --------
    Basic initialization in the base config environment:

    >>> kedro dagster init --env base

    Force overwrite existing integration files:

    >>> kedro dagster init -e base --force

    Run silently (no success messages):

    >>> kedro dagster init -e base --silent
    """
    scaffold_dagster_files(env=env, force=force, silent=silent)


@dagster_commands.command(name="resolve-patterns")
@click.option(
    "--env",
    "-e",
    default="local",
    help="The Kedro environment to load.",
)
def resolve_patterns(env: str) -> None:
    """Print the concrete jobs derived from the job factories and pipelines.

    The analogue of ``kedro catalog resolve-patterns``: renders every job factory
    (``jobs`` keys containing ``{placeholder}`` markers) against the active pipeline
    namespaces, plus any literal jobs, and lists the resulting job names with their
    pipeline, node namespaces, and schedule. No Dagster code location is built.

    Parameters
    ----------
    env : str
        Kedro configuration environment to load. Defaults to ``"local"``.

    Examples
    --------
    >>> kedro dagster resolve-patterns -e local
    """
    resolve_job_patterns(env=env)


@dagster_commands.command(name="list-patterns")
@click.option(
    "--env",
    "-e",
    default="local",
    help="The Kedro environment to load.",
)
def list_patterns(env: str) -> None:
    """List the job-factory keys (``jobs`` keys containing ``{placeholder}`` markers).

    The analogue of ``kedro catalog list-patterns``. Literal (non-factory) job keys
    are not listed.

    Parameters
    ----------
    env : str
        Kedro configuration environment to load. Defaults to ``"local"``.

    Examples
    --------
    >>> kedro dagster list-patterns -e local
    """
    list_job_patterns(env=env)


if DAGSTER_VERSION >= (1, 10, 6):

    class DgProxyCommand(click.Command):
        """A Click command that proxies to a `dg <name>` command while showing its options in help.

        This keeps the wrapper lightweight (env + passthrough ARGS) but augments the help output
        to include the underlying `dg` command's options so users see the full set of flags.
        """

        def __init__(self, *args: Any, underlying_cmd: click.Command | None = None, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._underlying_cmd = underlying_cmd

        def format_options(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
            """Render wrapper options plus underlying dg command options."""
            # Render our wrapper's options and the single "Options:" header
            super().format_options(ctx, formatter)

            # Then append the underlying dg command's options if available
            if not isinstance(self._underlying_cmd, click.Command):
                return
            try:
                uctx = click.Context(self._underlying_cmd)
                rows: list[tuple[str, str]] = []
                for p in getattr(self._underlying_cmd, "params", []):
                    if isinstance(p, click.Parameter):
                        rec = p.get_help_record(uctx)
                        if rec:
                            rows.append(rec)
                if rows:
                    formatter.write_dl(rows)
            except Exception:  # pragma: no cover  # noqa: S110
                # If the underlying command structure changes, don't break help output
                pass

    def _register_dg_commands() -> None:
        """Dynamically register all 'dg' CLI commands under 'kedro dagster'.

        Each command gets an additional '--env/-e' option and forwards all other
        args/options to the underlying 'dg' command via a subprocess. The subprocess
        is executed within a Kedro session context to ensure project settings are
        correctly initialized. We also set a few environment variables so the child
        process can pick up the Kedro project and environment if needed. The wrapper
        exits with the exit code of 'dg' when it is not 0.
        """
        # Discover the available dg commands from the official CLI entrypoint factory
        dg_root: click.Group = create_dg_cli()
        dg_ctx = click.Context(dg_root)
        dg_command_names = dg_root.list_commands(dg_ctx)

        # Skip commands we already expose explicitly in this group
        existing = set(getattr(dagster_commands, "commands", {}).keys())
        wrapped_command_names = [cmf for cmf in dg_command_names if cmf not in existing]

        for cmd_name in wrapped_command_names:
            cmd_obj = dg_root.get_command(dg_ctx, cmd_name)

            def _callback_factory(name: str) -> Any:
                """Return a Click callback that proxies to 'dg <name>'."""

                def _callback(env: str, args: tuple[str, ...]) -> None:
                    """Wrapper around 'dg <name>' executed within a Kedro session."""

                    project_path = find_kedro_project(Path.cwd()) or Path.cwd()

                    env_vars = os.environ.copy()
                    # Set Kedro env vars so child process can pick them up if needed
                    env_vars["KEDRO_ENV"] = env

                    # Execute the original 'dg' command, forwarding all extra args.
                    # Fixed executable name and a resolved PATH lookup are intentional
                    # for this CLI passthrough; args are the user's own shell input.
                    returncode = subprocess.call(["dg", name, *args], cwd=str(project_path), env=env_vars)  # noqa: S603, S607
                    # Exit with the code of 'dg', so a failure is not reported as success.
                    if returncode != 0:
                        raise SystemExit(returncode)

                return _callback

            # Build a lightweight wrapper with env option and passthrough args
            params: list[click.Parameter] = [
                click.Option(["--env", "-e"], required=False, default="local", help="The Kedro environment to use"),
                click.Argument(["args"], nargs=-1, type=click.UNPROCESSED),
            ]
            # Prefer the underlying command's help/description if available
            help_text = (getattr(cmd_obj, "help", None) or "").strip()
            help_text = f" Kedro-Dagster wrapper around 'dg {cmd_name}'. " + help_text
            cmd = DgProxyCommand(
                name=cmd_name,
                params=params,
                callback=_callback_factory(cmd_name),
                help=help_text,
                context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
                underlying_cmd=cmd_obj,
            )
            dagster_commands.add_command(cmd)

    # Register dg commands at import time so they appear in 'kedro dagster --help'
    _register_dg_commands()

else:

    @dagster_commands.command()
    @click.option(
        "--env",
        "-e",
        required=False,
        default="local",
        help="The Kedro environment within conf folder we want to retrieve",
    )
    @click.option(
        "--log-level",
        required=False,
        help="The level of the event tracked by the loggers",
    )
    @click.option(
        "--log-format",
        required=False,
        help="The format of the logs",
    )
    @click.option(
        "--port",
        "-p",
        required=False,
        help="The port to listen on",
    )
    @click.option(
        "--host",
        "-h",
        required=False,
        help="The network address to listen on",
    )
    @click.option(
        "--live-data-poll-rate",
        required=False,
        help="The rate at which to poll for new data",
    )
    def dev(
        env: str,
        log_level: Literal["debug", "info", "warning", "error", "critical"],
        log_format: Literal["color", "json", "default"],
        port: str,
        host: str,
        live_data_poll_rate: str,
    ) -> None:
        """Launch the Dagster developer UI for this Kedro project (Dagster < 1.10.6).

        Bootstraps the Kedro project, resolves the Dagster ``python_file`` from the
        Kedro-Dagster configuration, and invokes ``dagster dev`` with the provided options.
        Use this for local development to iterate on assets, jobs, schedules, sensors.

        Parameters
        ----------
        env : str
            Kedro configuration environment to load (e.g., ``"local"``, ``"base"``, ``"prod"``).
        log_level : Literal["debug", "info", "warning", "error", "critical"]
            Log verbosity for Dagster.
        log_format : Literal["color", "json", "default"]
            Output format for logs.
        port : str
            HTTP port to bind the Dagster web UI.
        host : str
            Interface or IP to bind (e.g., ``"127.0.0.1"`` or ``"0.0.0.0"``).
        live_data_poll_rate : str
            Polling interval in seconds when live data is enabled.

        Examples
        --------
        Start the UI with the local environment on default port:

        >>> kedro dagster dev -e local

        Use JSON logs and custom port:

        >>> kedro dagster dev -e local --log-format json --log-level info --port 3000

        """
        # Lazy import to avoid circular dependency
        from kedro.framework.startup import bootstrap_project

        project_path = find_kedro_project(Path.cwd()) or Path.cwd()
        project_metadata = bootstrap_project(project_path)
        package_name = project_metadata.package_name
        definitions_py = "definitions.py"
        definitions_py_path = project_path / "src" / package_name / definitions_py

        env_vars = os.environ.copy()
        # Set Kedro env vars so child process can pick them up if needed
        env_vars["KEDRO_ENV"] = env

        # call dagster dev with specific options.
        # Fixed executable name and a resolved PATH lookup are intentional for
        # launching the local Dagster dev server; no untrusted input is executed.
        subprocess.call(  # noqa: S603
            [  # noqa: S607
                "dagster",
                "dev",
                "--python-file",
                definitions_py_path,
                "--log-level",
                log_level,
                "--log-format",
                log_format,
                "--host",
                host,
                "--port",
                port,
                "--live-data-poll-rate",
                live_data_poll_rate,
            ],
            cwd=str(project_path),
            env=env_vars,
        )
