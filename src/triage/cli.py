from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Dict, List, NoReturn, Optional
from urllib.parse import quote as _urlquote

import typer
import yaml
from dotenv import load_dotenv
from rich import box
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from sqlalchemy.engine import make_url

from triage.adapters.forward import predict_forward
from triage.adapters.retrain import retrain_and_predict
from triage.artifacts import (
    archive_experiment,
    collect,
    delete_outputs,
    gc_candidates,
    purge,
)
from triage.component.results_schema import (
    db_history,
    downgrade_db,
    stamp_db,
    upgrade_db,
)
from triage.component.timechop import Timechop
from triage.logging import configure_logging, get_logger
from triage.profiles import InProcessExecution, load_profile
from triage.sources import (
    bump_source,
    check_drift,
    get_source,
    list_sources,
    register_source,
)
from triage.util.db import DictRowPool, connection_pool, returned_row

if TYPE_CHECKING:
    from triage.diagnostics.leakage import Finding, LeakageReport
    from triage.plots import PlotResult

logger = get_logger(__name__)
console = Console()

app = typer.Typer(
    help="Manage Triage experiments, results schema, and post-modeling utilities.",
    add_completion=False,
)
db_app = typer.Typer(help="Administer the Triage results schema and helpers.")
app.add_typer(db_app, name="db")
source_app = typer.Typer(
    help="Manage declared data sources and their version pins (ADR-0014)."
)
app.add_typer(source_app, name="source")
project_app = typer.Typer(
    help="Project lifecycle — registry row + database + triage schema (ADR-0002)."
)
app.add_typer(project_app, name="project")
runs_app = typer.Typer(
    help="Inspect runs — list/show/tail (the TUI's Runs screen, headless) and the"
    " AWS Batch status backfill (cloud-profile-spec §7)."
)
app.add_typer(runs_app, name="runs")
postmodel_app = typer.Typer(
    help="Postmodeling diagnostics — compute from the matrix once, persist to PG,"
    " read anywhere (ADR-0011; docs/postmodeling.md)."
)
app.add_typer(postmodel_app, name="postmodel")
model_app = typer.Typer(help="Inspect a single trained model (headless, ADR-0012).")
app.add_typer(model_app, name="model")
actions_app = typer.Typer(
    help="The TUI's Actions palette, headless: just recipes + CLI verbs as subprocesses."
)
app.add_typer(actions_app, name="actions")
check_app = typer.Typer(
    help="Checks of an experiment config against the project database. They change"
    " nothing: every check ends in ROLLBACK and never commits (ADR-0034)."
)
app.add_typer(check_app, name="check")
plot_app = typer.Typer(
    help="Draw the diagnostics as figures for reports and slides — SVG, PNG or PDF, by"
    " the output's extension — from the rows the dashboard reads."
)
app.add_typer(plot_app, name="plot")
experiment_app = typer.Typer(
    help="Inspect one Experiment: identity, validation, plan, history."
)
app.add_typer(experiment_app, name="experiment")

DEFAULT_DATABASE_FILE = pathlib.Path("database.yaml")
DEFAULT_SETUP_FILE = pathlib.Path("experiment.py")

# Config-version label shown by `analyze-config`; inlined here now that the inherited
# experiments package (its former home) is removed in the greenfield strip.
CONFIG_VERSION = "v8"


@dataclass
class CLIState:
    """Resolved CLI context. ``db_url`` is ``None`` when no project-DB config was found —
    resolution is lazy so registry-only commands (``triage project …``) run without one;
    ``db_error`` carries the original resolution error for the command that does need it.
    """

    db_url: Optional[str]
    setup_path: Optional[pathlib.Path]
    db_error: Optional[str] = None
    dbfile: Optional[pathlib.Path] = None


def natural_number(value: int) -> int:
    if value <= 0:
        raise typer.BadParameter(f"{value} is not a natural number")
    return value


def _optional_positive(value: Optional[float]) -> Optional[float]:
    if value is not None and not value > 0:
        raise typer.BadParameter(f"{value:g} is not a positive duration")
    return value


def _positive_times(value: Optional[str]) -> Optional[list[float]]:
    """``--times 7,14,30``: positive durations, comma-separated."""
    if value is None:
        return None
    try:
        times = [float(v) for v in value.split(",") if v.strip()]
    except ValueError:
        raise typer.BadParameter(
            f"{value!r} is not a comma-separated list of durations (e.g. 7,14,30)"
        ) from None
    if not times or any(not t > 0 for t in times):
        raise typer.BadParameter(f"{value!r} — every time must be a positive duration")
    return times


def _optional_natural(value: Optional[int]) -> Optional[int]:
    return None if value is None else natural_number(value)


def parse_date(value: str | datetime) -> datetime:
    # Handle when typer passes the value directly as datetime
    if isinstance(value, datetime):
        return value
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise typer.BadParameter(
            f"{value} is an invalid date (expected YYYY-MM-DD)"
        ) from exc


def _plot_date(value: Optional[str]) -> Optional[str]:
    return parse_date(value).date().isoformat() if value else None


def load_file_from_store(path: str) -> str:
    """Read a config file's text through the profile storage seam (cloud-profile-spec §3).

    Dispatches by URI scheme, so a local path AND the ``s3://…`` config URI the cloud Batch
    container reads (``triage run --profile cloud --config s3://…``) share one code path.
    Replaces the retired inherited ``Store.factory`` (cloud-profile-spec §3).
    """
    from triage.profiles.storage import storage_for_root

    storage = storage_for_root(path)
    with storage.open_input(path) as fd:
        return fd.read().decode("utf-8")


def load_yaml_from_store(path: str) -> Dict[str, Any]:
    contents = load_file_from_store(path)
    return yaml.full_load(contents) or {}


def resolve_db_url(dbfile: Optional[pathlib.Path]) -> str:
    """Resolve database URL from multiple sources.

    Precedence order:
    1. --dbfile CLI argument
    2. database.yaml in current directory
    3. DATABASE_URL environment variable
    4. PGHOST, PGUSER, PGDATABASE, PGPASSWORD, PGPORT (PostgreSQL standard)
    5. .env file (loaded automatically)
    """
    # Load .env file if it exists in current directory
    env_path = pathlib.Path.cwd() / ".env"
    logger.debug(f"Looking for .env file at: {env_path}")
    logger.debug(f".env file exists: {env_path.exists()}")

    if env_path.exists():
        # override=False: an explicit inline PG*/DATABASE_URL on the command must win over
        # .env (override=True silently clobbered it — DirtyDuck e2e finding 2026-06-21).
        dotenv_loaded = load_dotenv(dotenv_path=env_path, override=False)
        logger.debug(f"dotenv loaded from {env_path}: {dotenv_loaded}")
    else:
        logger.debug("No .env file found, skipping")

    # Try explicit dbfile or default database.yaml
    if dbfile:
        # No warning here: --dbfile is the caller saying which database they mean.
        config = yaml.full_load(dbfile.read_text())
    elif DEFAULT_DATABASE_FILE.exists():
        config = yaml.full_load(DEFAULT_DATABASE_FILE.read_text())
        _warn_if_env_is_shadowed(DEFAULT_DATABASE_FILE, config)
    else:
        # Try DATABASE_URL environment variable
        environ_url = os.getenv("DATABASE_URL")
        if environ_url:
            # Convert to psycopg3 driver if using postgresql:// or postgresql+psycopg2://
            if environ_url.startswith("postgresql://"):
                environ_url = environ_url.replace(
                    "postgresql://", "postgresql+psycopg://", 1
                )
            elif environ_url.startswith("postgresql+psycopg2://"):
                environ_url = environ_url.replace(
                    "postgresql+psycopg2://", "postgresql+psycopg://", 1
                )
            return environ_url

        # Try PostgreSQL standard environment variables
        pg_host = os.getenv("PGHOST")
        pg_user = os.getenv("PGUSER")
        pg_database = os.getenv("PGDATABASE")
        pg_password = os.getenv("PGPASSWORD")
        pg_port = os.getenv("PGPORT")

        # Debug: Log what we found
        logger.debug(
            f"Environment variables: PGHOST={pg_host}, PGUSER={pg_user}, PGDATABASE={pg_database}, PGPASSWORD={'***' if pg_password else None}, PGPORT={pg_port}"
        )

        # If we have at least host and database, build URL from environment
        if pg_host and pg_database:
            return _compose_db_url(
                host=pg_host,
                user=pg_user or "postgres",
                password=pg_password,
                database=pg_database,
                port=int(pg_port) if pg_port else 5432,
            )

        # No configuration found
        raise typer.BadParameter(
            "Database connection not provided. Use one of:\n"
            "  --dbfile DATABASE.YAML\n"
            "  DATABASE_URL environment variable\n"
            "  PGHOST, PGUSER, PGDATABASE environment variables (PostgreSQL standard)\n"
            "  database.yaml file in current directory\n"
            "  .env file with PostgreSQL variables"
        )

    # Build URL from yaml config
    try:
        return _compose_db_url(
            host=config["host"],
            user=config["user"],
            password=config["pass"],
            database=config["db"],
            port=config["port"],
        )
    except KeyError as exc:
        raise typer.BadParameter(
            "database.yaml is missing required keys: host, user, pass, port, db"
        ) from exc


def _warn_if_env_is_shadowed(source: pathlib.Path, config: Dict[str, Any]) -> None:
    """Say out loud when a YAML file outranks a populated environment.

    The file winning is the documented precedence, not a bug — but the failure mode
    is silent and expensive: running any command from the repo root picks up the
    example ``database.yaml`` sitting there and targets the tutorial database even
    when ``PG*``/``DATABASE_URL`` point at production (this bit a host-project setup
    on 2026-08-11). Warn only when the environment names a *different* database, so
    the usual case where both agree stays quiet.
    """
    env_target = _env_db_target()
    if env_target is None:
        return

    file_target = (
        str(config.get("host")),
        str(config.get("port")),
        str(config.get("db")),
    )
    if env_target == file_target:
        return

    logger.warning(
        "Using %s (host=%s db=%s) — the environment points at host=%s db=%s and is "
        "being ignored. A config file outranks PG*/DATABASE_URL; pass --dbfile "
        "explicitly, or run from a directory without a database.yaml, to use the "
        "environment instead.",
        source,
        file_target[0],
        file_target[2],
        env_target[0],
        env_target[2],
    )


def _env_db_target() -> Optional[tuple[str, str, str]]:
    """``(host, port, database)`` the environment resolves to, or ``None`` if unset.

    Mirrors the env branches of ``resolve_db_url`` — including its default port — so
    the comparison is between what would actually be connected to, not between raw
    strings.
    """
    environ_url = os.getenv("DATABASE_URL")
    if environ_url:
        url = make_url(environ_url)
        return (str(url.host), str(url.port or 5432), str(url.database))

    pg_host = os.getenv("PGHOST")
    pg_database = os.getenv("PGDATABASE")
    if pg_host and pg_database:
        return (pg_host, os.getenv("PGPORT") or "5432", pg_database)

    return None


def _compose_db_url(
    *,
    host: str,
    user: str,
    database: str,
    port: int,
    password: Optional[str] = None,
) -> str:
    """Build a ``postgresql+psycopg://`` URL (the SQLAlchemy/alembic form; the app pool
    strips ``+psycopg``). Credentials are percent-encoded so special characters survive.
    """
    auth = _urlquote(str(user), safe="")
    if password:
        auth += ":" + _urlquote(str(password), safe="")
    return f"postgresql+psycopg://{auth}@{host}:{port}/{database}"


def resolve_setup_path(setup: Optional[pathlib.Path]) -> Optional[pathlib.Path]:
    if setup:
        return setup
    if DEFAULT_SETUP_FILE.exists():
        return DEFAULT_SETUP_FILE
    return None


def load_setup_module(setup_path: pathlib.Path) -> None:
    logger.info("Loading setup module at %s", setup_path)
    spec = importlib.util.spec_from_file_location("triage_config", str(setup_path))
    if not spec or not spec.loader:
        raise typer.BadParameter(f"Unable to load setup module from {setup_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[attr-defined]
    logger.info("Setup module loaded")


def get_state(ctx: typer.Context) -> CLIState:
    state = ctx.obj
    if not isinstance(state, CLIState):
        raise RuntimeError("CLI state is not initialized.")
    return state


def require_db_url(ctx: typer.Context) -> str:
    """The resolved project-database URL — raising the deferred resolution error if none."""
    state = get_state(ctx)
    if state.db_url is None:
        raise typer.BadParameter(state.db_error or "Database connection not provided.")
    return state.db_url


def get_pool(ctx: typer.Context):
    return connection_pool(require_db_url(ctx))


def short_description(value: Optional[str]) -> str:
    if not value:
        return "Not provided"
    stripped = " ".join(value.split())
    return textwrap.shorten(stripped, width=120, placeholder="…")


def describe_sql_block(block: Dict[str, Any]) -> str:
    if "query" in block and block["query"]:
        return short_description(block["query"])
    if "filepath" in block and block["filepath"]:
        path = pathlib.Path(block["filepath"])
        if path.exists():
            try:
                return short_description(path.read_text())
            except OSError:
                return f"SQL file at {path} (unreadable)"
        return f"SQL file reference: {block['filepath']}"
    return "Not specified"


def load_experiment_config(config_path: str) -> Dict[str, Any]:
    return load_yaml_from_store(config_path)


def _exit_on_bad_problem_blocks(config_data: Mapping[str, Any]) -> None:
    """Exit 1 on an unknown key or a bad value in cohort_config / label_config (#21), or in
    the target-history keys (history_period, fill_missing_periods)."""
    from triage.adapters.problem_config import (
        cohort_config_errors,
        label_config_errors,
    )
    from triage.adapters.target_history import target_history_config_errors

    errors = list(target_history_config_errors(config_data))
    if "cohort_config" in config_data:
        errors += cohort_config_errors(config_data["cohort_config"])
    if "label_config" in config_data:
        errors += label_config_errors(
            config_data["label_config"], config_data.get("problem_type")
        )
    for _, message in errors:
        console.print(f"[red]{message}[/red]")
    if errors:
        raise typer.Exit(code=1)


def _version_callback(value: bool) -> None:
    if value:
        from triage import __version__

        typer.echo(f"triage-pg {__version__}")
        raise typer.Exit()


@app.callback()
def triage_callback(
    ctx: typer.Context,
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Print the triage-pg version and exit.",
    ),
    dbfile: Optional[pathlib.Path] = typer.Option(
        None,
        "--dbfile",
        "-d",
        help="YAML file containing database connection information.",
    ),
    setup: Optional[pathlib.Path] = typer.Option(
        None,
        "--setup",
        "-s",
        help="Python module to import before executing commands.",
    ),
    log_level: str = typer.Option(
        "INFO",
        "--log-level",
        "-l",
        help="Logging level (TRACE, DEBUG, INFO, WARNING, ERROR, CRITICAL).",
        case_sensitive=False,
    ),
) -> None:
    # Reconfigure logging with the requested level
    configure_logging(default_level=log_level.upper())

    # Lazy resolution: registry-only commands (triage project …) must run without a project-DB
    # config, so a resolution failure is stored and raised by the first command that needs it.
    db_error: Optional[str] = None
    try:
        db_url: Optional[str] = resolve_db_url(dbfile)
    except typer.BadParameter as exc:
        db_url, db_error = None, str(exc)
    setup_path = resolve_setup_path(setup)
    if setup_path:
        load_setup_module(setup_path)
    ctx.obj = CLIState(
        db_url=db_url, setup_path=setup_path, db_error=db_error, dbfile=dbfile
    )
    if db_url is not None:
        # Never log credentials: strip the password from the URL before printing
        # (tutorials quote CLI output verbatim; real deployments carry real secrets).
        logger.info(
            "Using database %s", make_url(db_url).render_as_string(hide_password=True)
        )
    if setup_path:
        logger.info("Setup module: %s", setup_path)


@app.command("run")
def run_command(
    ctx: typer.Context,
    config: str = typer.Argument(
        ...,
        help="Greenfield experiment config YAML (problem_type, temporal_config,"
        " cohort_config, label_config, feature_config, grid_config, sources)."
        " Under --profile cloud this may be an s3:// URI the container reads.",
    ),
    project_path: pathlib.Path = typer.Option(
        pathlib.Path.cwd(),
        "--project-path",
        help="Local directory to store Parquet matrices + joblib models (local profile)."
        " Cloud derives s3://$TRIAGE_S3_BUCKET from the environment.",
    ),
    random_seed: int = typer.Option(
        0,
        "--random-seed",
        help="Deterministic seed stored on the run + passed to models.",
    ),
    profile: str = typer.Option(
        "local", "--profile", help="Run profile: 'local' or 'cloud' (ADR-0003)."
    ),
    cache_policy: str = typer.Option(
        "exact", "--cache-policy", help="Artifact cache policy: 'exact' or 'logical'."
    ),
) -> None:
    """Run a greenfield experiment end-to-end (cohort→labels→matrix→model→eval, ADR-0012).

    Builds the :class:`~triage.profiles.Profile` from ``--profile`` + the environment, opens the
    pool via ``profile.auth``, and wraps the headless core via ``profile.execution`` — in-process
    locally, or one AWS Batch job submitted (returning the ``job_id`` immediately) in cloud.
    """
    profile_obj = load_profile(
        # cloud builds its auth from TRIAGE_RDS_* env, not a dburl — don't require one
        # (the operator submit needs no DB config at all).
        profile,
        dburl=require_db_url(ctx) if profile == "local" else None,
        storage_root=str(project_path) if profile == "local" else None,
    )
    config_data = load_experiment_config(config)
    # Checked here as well as in run_experiment: a cloud submit hands the config to a Batch
    # job, and the error belongs in this terminal, not in the job's log.
    _exit_on_bad_problem_blocks(config_data)

    # Open a DB pool only when we run the experiment in THIS process: local always, and cloud
    # when we ARE the Batch worker (load_profile returns InProcessExecution inside the job — it
    # opens its own IAM pool in-VPC). The cloud *submit* seat gets BatchExecution and no pool:
    # it never touches the DB, and forcing a pool here would demand operator RDS reachability the
    # design avoids (the operator may only reach a private RDS through a bastion tunnel).
    runs_in_process = isinstance(profile_obj.execution, InProcessExecution)
    pool = profile_obj.auth.open_pool() if runs_in_process else None
    try:
        handle = profile_obj.execution.run(
            pool,
            config_data,
            storage=profile_obj.storage,
            storage_root=profile_obj.storage_root,
            random_seed=random_seed,
            profile=profile,
            cache_policy=cache_policy,
        )
    finally:
        if pool is not None:
            pool.close()

    if handle.batch_job_id is not None:
        console.print(
            f"[green]Submitted AWS Batch job[/green] [cyan]{handle.batch_job_id}[/cyan]"
            f" (config staged to {handle.config_uri}). The run completes asynchronously"
            " inside the job; poll Batch for its status."
        )
        return

    result = handle.run_result
    console.print(
        f"[green]Experiment {result.experiment_hash[:12]}… completed:[/green]"
        f" {result.num_runs} run(s), {result.num_models} model(s),"
        f" {result.num_predictions} prediction(s), {result.num_evaluations} evaluation(s)."
    )
    for run in result.runs:
        console.print(
            f"  [cyan]run {str(run.run_id)[:8]}…[/cyan] ([magenta]{run.feature_group}[/magenta]):"
            f" {run.num_models} model(s), {run.num_predictions} prediction(s),"
            f" {run.num_evaluations} evaluation(s)."
        )
    console.print(f"[cyan]storage:[/cyan] {profile_obj.storage_root}")


def _fmt(value, digits: int = 4) -> str:
    """Render a numeric cell — em-dash for NULL (e.g. regret-next-time on a last split)."""
    return "—" if value is None else f"{float(value):.{digits}f}"


def _fmt_share(value) -> str:
    """A 0..1 share as a percentage; em-dash for NULL."""
    return "—" if value is None else f"{float(value):.1%}"


def _coverage_note(values) -> None:
    """One dim line when the compared groups were scored on different shares of the rows."""
    from triage.diagnostics.readers import coverage_differs

    if coverage_differs(values):
        console.print(
            "[dim]The groups scored different shares of the labeled rows (coverage"
            " column), so each is evaluated on its own rows. Compare them on the rows all"
            " of them scored with --common-rows.[/dim]"
        )


def _parse_group_ids(value: str) -> list[int]:
    """``'12,15,19'`` as model group ids."""
    try:
        ids = [int(part) for part in value.split(",") if part.strip()]
    except ValueError as exc:
        raise typer.BadParameter(
            f"{value!r} is not a comma-separated list of model group ids"
        ) from exc
    if not ids or any(i <= 0 for i in ids):
        raise typer.BadParameter(f"{value!r} names no model group")
    return ids


def _resolve_experiment_hash(conn, prefix: str) -> str:
    """Resolve a (possibly truncated) experiment hash to the full one — fail loud.

    The run summary prints a 12-char prefix; every inspection command accepts it
    (like git). Ambiguity and unknown prefixes error with next steps.
    """
    from triage.overview import match_experiment_hashes

    rows = match_experiment_hashes(conn, prefix)
    if not rows:
        console.print(
            f"[red]No experiment matches {prefix!r} — list them with:"
            " select experiment_hash, name from triage.experiments;[/red]"
        )
        raise typer.Exit(code=1)
    if len(rows) > 1:
        console.print(
            f"[red]Ambiguous experiment prefix {prefix!r} — matches"
            f" {', '.join(h[:16] + '…' for h in rows)}.[/red]"
        )
        raise typer.Exit(code=1)
    return rows[0]


@app.command("leaderboard")
def leaderboard_command(
    ctx: typer.Context,
    experiment_hash: str = typer.Argument(..., help="Experiment (problem) hash."),
    metric: Optional[str] = typer.Option(
        None, "--metric", "-m", help="Filter to one metric (e.g. 'precision@')."
    ),
    parameter: Optional[str] = typer.Option(
        None, "--parameter", "-p", help="Filter to one parameter (e.g. '100_abs')."
    ),
    limit: int = typer.Option(20, "--limit", "-n", help="Max rows to print."),
    windowed: bool = typer.Option(
        False,
        "--windowed",
        help=(
            "Aggregate each model across its whole test window instead of showing one"
            " row per as_of_date: n_as_of_dates, value_mean, value_stddev, value_min"
            " from triage.evaluations_windowed (full cohort only). Answers 'is this"
            " model steady?', which a single date's value cannot."
        ),
    ),
    refresh: bool = typer.Option(
        False,
        "--refresh",
        help="Refresh the matview first (a run does this at its end; the TUI's R key"
        " runs this verb).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print raw rows as JSON."),
) -> None:
    """The experiment leaderboard, headless (ADR-0012) — the same ``triage.leaderboard``
    materialized view the dashboard reads (migration 0005).

    The matview is created WITH NO DATA and refreshed at run end; if no run has populated
    it yet this command refreshes it once and retries.

    With ``--windowed``, reads ``triage.evaluations_windowed`` instead — one row per
    (model, metric, parameter) rolled up over every evaluated as_of_date (migration
    0010). The two grains answer different questions: per-date is "how did it do at
    each prediction time", windowed is "how does it do across them".
    """
    from psycopg import errors as pg_errors

    from triage.diagnostics import readers

    engine = get_pool(ctx)

    def _refresh() -> None:
        with engine.connection() as conn:
            conn.execute("refresh materialized view triage.leaderboard")

    with engine.connection() as conn:
        full_hash = _resolve_experiment_hash(conn, experiment_hash)
    if refresh:
        _refresh()
        logger.info("Refreshed triage.leaderboard on request")

    def _read() -> List[Dict[str, Any]]:
        return readers.leaderboard(
            engine,
            full_hash,
            metric=metric,
            parameter=parameter,
            limit=limit,
            windowed=windowed,
        )

    if windowed:
        # A plain view over per-date rows — no matview, so no refresh dance.
        rows = _read()
    else:
        try:
            rows = _read()
        except pg_errors.ObjectNotInPrerequisiteState:
            _refresh()
            rows = _read()
        else:
            if not rows:
                # Populated but possibly STALE (e.g. a migration refreshed it before
                # this experiment evaluated) — refresh once and retry before
                # reporting empty.
                _refresh()
                rows = _read()
    if as_json:
        console.print_json(json.dumps(rows, default=str))
        return
    if not rows:
        console.print(
            "[yellow]No leaderboard rows — unknown experiment hash, or nothing has"
            " evaluated yet.[/yellow]"
        )
        return
    if windowed:
        # The title must name the grain: a windowed mean mistaken for a single date's
        # value is exactly the confusion this flag exists to remove.
        table = Table(
            title=(
                f"Leaderboard — experiment {experiment_hash[:12]}… (windowed: one row"
                " per model across all its evaluated as_of_dates)"
            ),
            box=box.SIMPLE_HEAVY,
        )
        for col in (
            "Group",
            "Model",
            "Algorithm",
            "Metric",
            "Param",
            "Dates",
            "Mean",
            "Stddev",
            "Min",
        ):
            table.add_column(col)
        for r in rows:
            table.add_row(
                str(r["model_group_id"]),
                str(r["model_id"]),
                str(r["model_type"]).rsplit(".", 1)[-1],
                r["metric"],
                r["parameter"],
                str(r["n_as_of_dates"]),
                _fmt(r["value_mean"]),
                _fmt(r["value_stddev"]),
                _fmt(r["value_min"]),
            )
        console.print(table)
        return
    table = Table(
        title=f"Leaderboard — experiment {experiment_hash[:12]}…", box=box.SIMPLE_HEAVY
    )
    for col in ("Group", "Model", "Algorithm", "Metric", "Param", "As-of", "Value"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            str(r["model_group_id"]),
            str(r["model_id"]),
            str(r["model_type"]).rsplit(".", 1)[-1],
            r["metric"],
            r["parameter"],
            str(r["as_of_date"]),
            _fmt(r["value"]),
        )
    console.print(table)


@app.command("models")
def models_command(
    ctx: typer.Context,
    experiment_hash: str = typer.Argument(..., help="Experiment (problem) hash."),
    metric: Optional[str] = typer.Option(
        None,
        "--metric",
        "-m",
        help="Metric (default: the experiment's most-evaluated).",
    ),
    parameter: Optional[str] = typer.Option(
        None, "--parameter", "-p", help="Metric parameter (e.g. '100_abs')."
    ),
    group: Optional[int] = typer.Option(
        None, "--group", "-g", help="Drill into one model group's members."
    ),
    as_json: bool = typer.Option(False, "--json", help="Print raw rows as JSON."),
) -> None:
    """Model groups at a glance (avg ± σ, max regret, avg fit time) — or, with
    ``--group``, the group's member models with each one's Δ vs the group mean.

    Headless twin of the dashboard's Model Groups tab / group sheet (ADR-0012): the
    numbers come from the same ``triage.audition`` / ``evaluations_windowed`` objects.
    """
    from triage.diagnostics import readers

    engine = get_pool(ctx)
    with engine.connection() as conn:
        experiment_hash = _resolve_experiment_hash(conn, experiment_hash)
    if metric is None or parameter is None:
        chosen = readers.default_metric(engine, experiment_hash, metric)
        if chosen is None:
            console.print(
                "[yellow]No evaluated test splits for this experiment yet.[/yellow]"
            )
            raise typer.Exit(code=1)
        metric = metric or chosen[0]
        parameter = parameter if parameter is not None else chosen[1]
    params = {"h": experiment_hash, "m": metric, "p": parameter, "g": group}

    with engine.connection() as conn:
        if group is None:
            rows = readers.model_groups(engine, experiment_hash, metric, parameter)
            if as_json:
                console.print_json(json.dumps(rows, default=str))
                return
            table = Table(
                title=(
                    f"Model groups — experiment {experiment_hash[:12]}…"
                    f"  ({metric}{parameter and ' ' + parameter or ''})"
                ),
                box=box.SIMPLE_HEAVY,
            )
            for col in (
                "Group",
                "Algorithm",
                "Models",
                "Avg ± σ",
                "Max regret",
                "Avg fit",
                "Coverage",
            ):
                table.add_column(col)
            for r in rows:
                dur = r["avg_duration_ms"]
                table.add_row(
                    str(r["model_group_id"]),
                    str(r["model_type"]).rsplit(".", 1)[-1],
                    str(r["n_models"]),
                    f"{_fmt(r['avg_value'])} ± {_fmt(r['stddev_value'])}",
                    _fmt(r["max_regret"]),
                    f"{dur / 1000:.1f}s" if dur is not None else "—",
                    _fmt_share(r["coverage"]),
                )
            console.print(table)
            _coverage_note([r["coverage"] for r in rows])
            return

        group_avg = (
            conn.execute(
                "select avg_value from triage.audition"
                " where experiment_hash = %(h)s and model_group_id = %(g)s"
                "   and metric = %(m)s and parameter = %(p)s",
                params,
            ).fetchone()
            or {}
        ).get("avg_value")
        rows = conn.execute(
            "select m.model_id, m.train_end_time, m.train_duration_ms, w.value_mean"
            " from triage.current_models m"
            " join triage.runs r on r.run_id = m.run_id"
            " left join triage.evaluations_windowed w"
            "        on w.model_id = m.model_id and w.split_kind = 'test'"
            "       and w.subset_hash = '' and w.metric = %(m)s and w.parameter = %(p)s"
            " where m.model_group_id = %(g)s and r.experiment_hash = %(h)s"
            " order by m.train_end_time, m.model_id",
            params,
        ).fetchall()
        if as_json:
            console.print_json(
                json.dumps({"group_avg": group_avg, "models": rows}, default=str)
            )
            return
        table = Table(
            title=(
                f"Group {group} members — {metric}{parameter and ' ' + parameter or ''}"
                + (f" (group avg {group_avg:.4f})" if group_avg is not None else "")
            ),
            box=box.SIMPLE_HEAVY,
        )
        for col in ("Model", "Train ≤", "Value (window mean)", "Δ vs group", "Fit"):
            table.add_column(col)
        for r in rows:
            delta = (
                r["value_mean"] - group_avg
                if r["value_mean"] is not None and group_avg is not None
                else None
            )
            dur = r["train_duration_ms"]
            table.add_row(
                str(r["model_id"]),
                str(r["train_end_time"] or "—"),
                _fmt(r["value_mean"]),
                f"{delta:+.4f}" if delta is not None else "—",
                f"{dur / 1000:.1f}s" if dur is not None else "—",
            )
        console.print(table)


#: ``model show`` notes a block of tied scores holding more than this share of the rows.
TIE_NOTE_SHARE = 0.10
#: Below this many labeled rows a bucket, ``model show`` suggests fewer buckets.
MIN_ROWS_PER_BIN = 20


def _print_deciles(
    calibration: list[dict[str, Any]],
    ties: Optional[dict[str, Any]],
    bins: int,
    cal_date: Any,
    problem_type: str,
) -> None:
    """The calibration deciles of ``model show``, with the tie and bucket-size notes."""
    classifier = problem_type == "classification"
    title = (
        "Deciles with lift" if problem_type == "regression_ranking" else "Calibration"
    )
    t = Table(title=f"{title} @ {cal_date}", box=box.SIMPLE_HEAVY)
    cols = ["Decile", "n", "Mean score", "Mean outcome", "Lift"]
    for col in cols + (["Realized"] if classifier else []):
        t.add_column(col)
    for c in calibration:
        cells = [
            str(c["decile"]),
            str(c["n"]),
            _fmt(c["avg_score"]),
            _fmt(c["mean_outcome"]),
            _fmt(c["lift"], 2),
        ]
        t.add_row(*cells, *([_fmt(c["realized_rate"])] if classifier else []))
    console.print(t)
    if ties is not None and (ties["largest_tie_share"] or 0) > TIE_NOTE_SHARE:
        console.print(
            f"[dim]{ties['largest_tie_share']:.0%} of rows share score"
            f" {ties['largest_tie_score']:.4g} — tied rows are kept in one"
            " decile[/dim]"
        )
    n_labeled = sum(c["n"] for c in calibration)
    if n_labeled / bins < MIN_ROWS_PER_BIN and bins > 5:
        console.print(
            f"[dim]{n_labeled} labeled rows over {bins} buckets is under"
            f" {MIN_ROWS_PER_BIN} a bucket — try --bins 5[/dim]"
        )


@model_app.command("show")
def model_show(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    as_json: bool = typer.Option(False, "--json", help="Print the raw card as JSON."),
    bins: int = typer.Option(
        10,
        "--bins",
        callback=natural_number,
        help="Score buckets of the calibration table. Tied scores share one bucket.",
    ),
) -> None:
    """One model's card, headless: identity, windowed evaluations, top importances,
    calibration deciles, and the top crosstab features when a diagnostics pass ran."""
    from triage.diagnostics import readers

    engine = get_pool(ctx)
    with engine.connection() as conn:
        card = conn.execute(
            "select m.model_id, m.model_group_id, mg.model_type, mg.hyperparameters,"
            "       m.train_end_time, m.training_label_timespan::text as label_timespan,"
            "       m.train_duration_ms, m.model_size_bytes,"
            "       triage.model_problem_type(m.model_id)::text as problem_type"
            " from triage.models m"
            " join triage.model_groups mg on mg.model_group_id = m.model_group_id"
            " where m.model_id = %(m)s",
            {"m": model_id},
        ).fetchone()
        if card is None:
            console.print(f"[red]No model with id {model_id}.[/red]")
            raise typer.Exit(code=1)
        windowed = conn.execute(
            "select metric, parameter, n_as_of_dates, value_mean, value_min, value_max"
            " from triage.evaluations_windowed"
            " where model_id = %(m)s and split_kind = 'test' and subset_hash = ''"
            " order by metric, parameter",
            {"m": model_id},
        ).fetchall()
        importances = conn.execute(
            "select feature, feature_importance from triage.feature_importances"
            " where model_id = %(m)s order by rank_abs nulls last limit 10",
            {"m": model_id},
        ).fetchall()
        crosstabs = conn.execute(
            "select feature, ratio from triage.crosstabs"
            " where model_id = %(m)s and stat = 'mean' and comparison = 'rest'"
            "   and ratio is not null and ratio > 0"
            " order by abs(ln(ratio)) desc limit 5",
            {"m": model_id},
        ).fetchall()
    # the latest evaluated test date, at the training label timespan
    cal = readers.calibration(engine, model_id, bins=bins)
    calibration = cal["deciles"] if cal is not None else []
    ties = cal["ties"] if cal is not None else None
    cal_date = cal["as_of_date"] if cal is not None else None

    if as_json:
        console.print_json(
            json.dumps(
                {
                    "card": card,
                    "windowed": windowed,
                    "importances": importances,
                    "calibration": calibration,
                    "calibration_ties": ties,
                    "crosstabs": crosstabs,
                },
                default=str,
            )
        )
        return

    hp = json.dumps(card["hyperparameters"] or {}, sort_keys=True)
    console.print(
        Panel.fit(
            f"[bold]{str(card['model_type']).rsplit('.', 1)[-1]}[/bold]"
            f" · group {card['model_group_id']}\n"
            f"hyperparameters: {hp[:100]}\n"
            f"trained ≤ {card['train_end_time']}"
            f" · label window {card['label_timespan'] or '—'}"
            + (
                f" · fit {card['train_duration_ms'] / 1000:.1f}s"
                if card["train_duration_ms"] is not None
                else ""
            ),
            title=f"model {model_id}",
        )
    )
    # A ranking model is read by where its outcome sits: its deciles with lift come first.
    ranking = card["problem_type"] == "regression_ranking"
    if calibration and ranking:
        _print_deciles(calibration, ties, bins, cal_date, card["problem_type"])
    if windowed:
        t = Table(title="Evaluations (test window)", box=box.SIMPLE_HEAVY)
        for col in ("Metric", "Param", "Dates", "Mean", "Min", "Max"):
            t.add_column(col)
        for w in windowed:
            t.add_row(
                w["metric"],
                w["parameter"],
                str(w["n_as_of_dates"]),
                _fmt(w["value_mean"]),
                _fmt(w["value_min"]),
                _fmt(w["value_max"]),
            )
        console.print(t)
    if importances:
        t = Table(title="Top features", box=box.SIMPLE_HEAVY)
        t.add_column("Feature")
        t.add_column("Importance")
        for f in importances:
            t.add_row(f["feature"], _fmt(f["feature_importance"]))
        console.print(t)
    if calibration and not ranking:
        _print_deciles(calibration, ties, bins, cal_date, card["problem_type"])
    if crosstabs:
        t = Table(title="Crosstabs (top |log ratio|)", box=box.SIMPLE_HEAVY)
        t.add_column("Feature")
        t.add_column("Ratio")
        for c in crosstabs:
            t.add_row(c["feature"], _fmt(c["ratio"], 2))
        console.print(t)
    else:
        console.print(
            "[dim]no crosstabs persisted — run `triage postmodel crosstabs"
            f" {model_id}`[/dim]"
        )


@model_app.command("curve")
def model_curve(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    as_of_date: Optional[str] = typer.Option(
        None,
        "--date",
        help="Test as_of_date (YYYY-MM-DD). Default: the model's latest test date.",
    ),
    subset: Optional[str] = typer.Option(
        None,
        "--subset",
        help="Subset name or subset_hash (a prefix is enough). The subset becomes the"
        " population: its members are ranked among themselves, as subset metrics are.",
    ),
    points: int = typer.Option(
        20,
        "--points",
        callback=natural_number,
        help="Rows to print: the cuts at k = ceil(i·N/points), i = 1..points, so the row"
        " at 10% is precision@10_pct's cut.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the points as JSON."),
) -> None:
    """The Rayid curve of one test date: precision and recall at each population cut, and
    the population's base rate (labeled positives ÷ labeled rows).

    Reads ``triage.model_threshold_curve`` — the ranks, label pin and horizon the stored
    ``precision@``/``recall@`` come from (ADR-0033), so a row at k agrees with the stored
    metric at k. Classification and regression_ranking models (positive means
    outcome > 0).
    """
    from triage import problem_types
    from triage.diagnostics.readers import resolve_subset

    date_str = parse_date(as_of_date).date().isoformat() if as_of_date else None
    engine = get_pool(ctx)
    with engine.connection() as conn:
        if (
            conn.execute(
                "select 1 from triage.models where model_id = %(m)s", {"m": model_id}
            ).fetchone()
            is None
        ):
            console.print(f"[red]No model with id {model_id}.[/red]")
            raise typer.Exit(code=1)
        try:
            problem_types.require(engine, "model curve", model_id)
        except problem_types.WrongProblemType as exc:
            _plot_fail(str(exc), 2)
        subset_hash, subset_name = "", None
        if subset:
            # an unknown subset is a NotFoundError, an ambiguous prefix a ValueError
            try:
                subset_hash, subset_name = resolve_subset(engine, subset)
            except ValueError as exc:
                console.print(f"[red]{exc}[/red]")
                raise typer.Exit(code=1) from exc
        if date_str is None:
            # the date the curve function defaults to, resolved here to print it
            latest = returned_row(
                conn.execute(
                    "select max(as_of_date) as d from triage.predictions"
                    " where model_id = %(m)s and split_kind = 'test'",
                    {"m": model_id},
                ).fetchone()  # an aggregate SELECT always yields one row
            )["d"]
            if latest is None:
                console.print(
                    f"[red]Model {model_id} has no test predictions — the curve is drawn"
                    " over one scored test date.[/red]"
                )
                raise typer.Exit(code=1)
            date_str = latest.isoformat()
        rows = conn.execute(
            "with c as ("
            "    select * from triage.model_threshold_curve(%(m)s, %(d)s::date, %(s)s)"
            "), n as (select max(k) as n from c)"
            " select c.k, c.pct, c.prec, c.rec, c.base_rate, c.tp, c.fp, c.fn, c.tn,"
            "        n.n as population"
            " from c cross join n"
            " where c.k in (select ceil(i * n.n::numeric / %(p)s::int)::int"
            "               from generate_series(1, %(p)s::int) as i)"
            " order by c.k",
            {"m": model_id, "d": date_str, "s": subset_hash, "p": points},
        ).fetchall()
        if not rows:
            test_dates = [
                str(r["as_of_date"])
                for r in conn.execute(
                    "select distinct as_of_date from triage.predictions"
                    " where model_id = %(m)s and split_kind = 'test'"
                    " order by as_of_date",
                    {"m": model_id},
                ).fetchall()
            ]
            if subset_hash and date_str in test_dates:
                console.print(
                    f"[red]Subset {subset_name or subset_hash} has no members among"
                    f" model {model_id}'s test predictions at {date_str}.[/red]"
                )
            else:
                console.print(
                    f"[red]Model {model_id} has no test predictions at {date_str} — its"
                    f" test dates: {', '.join(test_dates) or 'none'}.[/red]"
                )
            raise typer.Exit(code=1)

    population = rows[0]["population"]
    base_rate = rows[0]["base_rate"]
    if as_json:
        console.print_json(
            json.dumps(
                {
                    "model_id": model_id,
                    "as_of_date": date_str,
                    "subset_hash": subset_hash,
                    "subset_name": subset_name,
                    "population": population,
                    "base_rate": base_rate,
                    "points": [
                        {key: r[key] for key in r if key != "population"} for r in rows
                    ],
                },
                default=str,
            )
        )
        return

    heading = f"[bold]Threshold curve[/bold] — model {model_id} @ {date_str}"
    if subset_hash:
        heading += f" · subset {subset_name or subset_hash[:12]}"
    console.print(heading)
    console.print(
        f"[dim]{population} scored row(s); base rate = labeled positives ÷ labeled"
        " rows[/dim]"
    )
    table = Table(box=box.SIMPLE_HEAVY)
    for col in ("k", "% pop", "Precision", "Recall", "Base rate"):
        table.add_column(col, justify="right")
    for r in rows:
        table.add_row(
            str(r["k"]),
            f"{100 * r['pct']:.1f}%",
            _fmt(r["prec"]),
            _fmt(r["rec"]),
            _fmt(r["base_rate"]),
        )
    console.print(table)
    if base_rate is None:
        console.print(
            "[dim]no labeled rows in this population — precision, recall and the base"
            " rate are undefined[/dim]"
        )


@app.command("audition")
def audition_command(
    ctx: typer.Context,
    experiment_hash: str = typer.Argument(
        ..., help="Experiment (problem) hash to audition."
    ),
    metric: Optional[str] = typer.Option(
        None,
        "--metric",
        "-m",
        help="Metric (default: the experiment's most-evaluated).",
    ),
    parameter: Optional[str] = typer.Option(
        None, "--parameter", "-p", help="Metric parameter (e.g. '100_abs')."
    ),
    rule: str = typer.Option(
        "best_average_value",
        "--rule",
        help="Selection rule for the headline pick (any of the 8 standard rules).",
    ),
    from_date: Optional[datetime] = typer.Option(
        None,
        "--from",
        help="Only consider splits on or after this date (YYYY-MM-DD). Use it to select on"
        " a regime — the last two seasons — rather than over all of history (#13).",
    ),
    to_date: Optional[datetime] = typer.Option(
        None,
        "--to",
        help="Only consider splits on or before this date (YYYY-MM-DD).",
    ),
    common_rows: bool = typer.Option(
        False,
        "--common-rows",
        help="Compare the groups on the labeled rows every one of them scored: register"
        " those rows as a Subset, evaluate each model on it, and select on it.",
    ),
    groups: Optional[str] = typer.Option(
        None,
        "--groups",
        help="With --common-rows: the model groups to compare, comma-separated."
        " Default: every group of the experiment.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the raw result as JSON."),
) -> None:
    """Model selection over the in-PG audition views (ADR-0007), headless (ADR-0012).

    Replaces the retired config-file audition (``component/audition``): the ranking
    (avg±σ, distance-from-best, max regret, regret-next-time), one pick per standard
    selection rule, and the audition-vs-leaderboard divergence — straight from
    ``triage.audition`` / ``audition_pick()`` / ``selected_model()``, the same objects
    the dashboard's Audition tab renders.
    """
    from triage.component.catwalk.in_pg_evaluation import AUDITION_RULES

    from triage.diagnostics import readers

    rule_names = [name for name, _ in AUDITION_RULES]
    if rule not in rule_names:
        raise typer.BadParameter(
            f"unknown audition rule {rule!r} — one of: {', '.join(rule_names)}"
        )
    if groups is not None and not common_rows:
        raise typer.BadParameter("--groups selects the groups of --common-rows")
    group_ids = _parse_group_ids(groups) if groups is not None else None

    engine = get_pool(ctx)
    with engine.connection() as conn:
        experiment_hash = _resolve_experiment_hash(conn, experiment_hash)
    common = None
    if common_rows:
        from triage.adapters.common_rows import evaluate_on_common_rows

        try:
            common = evaluate_on_common_rows(engine, experiment_hash, group_ids)
        except ValueError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=2) from exc
    subset_hash = common.subset_hash if common is not None else ""
    coverage = {
        r["model_group_id"]: r["coverage"]
        for r in readers.coverage(engine, experiment_hash)
    }
    with engine.connection() as conn:
        # Default (metric, parameter): the experiment's most-evaluated pair.
        if metric is None or parameter is None:
            sql = (
                "select metric, parameter, sum(n_splits_evaluated) as n"
                " from triage.audition where experiment_hash = %(h)s"
            )
            if metric is not None:
                sql += " and metric = %(m)s"
            sql += (
                " group by metric, parameter order by n desc, metric, parameter limit 1"
            )
            row = conn.execute(sql, {"h": experiment_hash, "m": metric}).fetchone()
            if row is None:
                console.print(
                    "[yellow]No evaluated test splits for this experiment yet —"
                    " audition needs evaluations.[/yellow]"
                )
                raise typer.Exit(code=1)
            metric = metric or row["metric"]
            parameter = parameter if parameter is not None else row["parameter"]

        window_from = from_date.date() if from_date is not None else None
        window_to = to_date.date() if to_date is not None else None
        params = {
            "h": experiment_hash,
            "m": metric,
            "p": parameter,
            "f": window_from,
            "t": window_to,
            "s": subset_hash,
        }
        # audition_windowed with both bounds null is triage.audition exactly (migration 0022),
        # so one query serves both the windowed and the unwindowed case.
        ranking = conn.execute(
            "select model_group_id, n_splits_evaluated, avg_value, stddev_value,"
            "       avg_distance_from_best, max_regret,"
            "       avg_regret_next_time, max_regret_next_time"
            " from triage.audition_windowed(%(h)s, %(m)s, %(p)s, %(f)s, %(t)s, %(s)s)"
            " order by avg_distance_from_best asc, max_regret asc, model_group_id asc",
            params,
        ).fetchall()
        if not ranking:
            undefined = returned_row(
                conn.execute(
                    "select count(*) as n from triage.evaluations e"
                    " join triage.current_models m on m.model_id = e.model_id"
                    " join triage.runs r on r.run_id = m.run_id"
                    " where r.experiment_hash = %(h)s and e.metric = %(m)s"
                    "   and e.parameter = %(p)s and e.split_kind = 'test'"
                    "   and e.subset_hash = '' and e.value is null",
                    params,
                ).fetchone()  # an aggregate select always yields one row
            )["n"]
            why = ""
            if undefined and str(metric).startswith("pinball@"):
                why = (
                    f" All {undefined} stored value(s) are undefined: pinball@τ scores only"
                    " a model that forecasts the τ quantile, and no model here does."
                )
            elif undefined:
                why = f" All {undefined} stored value(s) are undefined (NULL)."
            console.print(
                f"[yellow]No audition rows for metric {metric!r}"
                f" parameter {parameter!r}.{why}[/yellow]"
            )
            raise typer.Exit(code=1)

        # One pick per standard rule (mirrors the dashboard's strategy panel).
        # best_average_two_metrics needs a SECOND metric — any other pair present.
        second = conn.execute(
            "select metric, parameter from triage.metric_catalog"
            " where not (metric = %(m)s and parameter = %(p)s)"
            " order by metric, parameter limit 1",
            params,
        ).fetchone()
        strategies: List[Dict[str, Any]] = []
        for rule_name, rule_params in AUDITION_RULES:
            if rule_name == "best_average_two_metrics":
                if second is None:
                    continue
                rule_params = {
                    "metric2": second["metric"],
                    "parameter2": second["parameter"],
                    "metric1_weight": 0.5,
                }
            gid = conn.execute(
                "select triage.audition_pick(%(h)s, %(m)s, %(p)s, %(r)s,"
                " %(rp)s::jsonb, %(f)s, %(t)s, %(s)s) as model_group_id",
                {**params, "r": rule_name, "rp": json.dumps(rule_params)},
            ).fetchone()
            strategies.append(
                {
                    "rule": rule_name,
                    "model_group_id": returned_row(gid)["model_group_id"],
                }
            )

        selected = conn.execute(
            "select * from triage.selected_model(%(h)s, %(m)s, %(p)s, %(r)s,"
            " %(f)s, %(t)s, %(s)s)",
            {**params, "r": rule},
        ).fetchone()

    if as_json:
        console.print_json(
            json.dumps(
                {
                    "experiment_hash": experiment_hash,
                    "metric": metric,
                    "parameter": parameter,
                    "rule": rule,
                    "window": {"from": window_from, "to": window_to},
                    "common_rows": None if common is None else common.__dict__,
                    "coverage": coverage,
                    "ranking": ranking,
                    "strategies": strategies,
                    "selected": selected,
                },
                default=str,
            )
        )
        return

    pick = next((s["model_group_id"] for s in strategies if s["rule"] == rule), None)
    # Say the window out loud: a narrowed table otherwise reads as a smaller experiment.
    window_note = ""
    if window_from is not None or window_to is not None:
        window_note = f"  ·  splits {window_from or 'start'} → {window_to or 'latest'}"
    if common is not None:
        window_note += (
            f"  ·  Subset {common.name!r}: {common.n_rows:,} rows on"
            f" {common.n_dates} date(s)"
        )
    table = Table(
        title=(
            f"Audition — experiment {experiment_hash[:12]}…"
            f"  ({metric}{parameter and ' ' + parameter or ''}){window_note}"
        ),
        box=box.SIMPLE_HEAVY,
    )
    for col in (
        "Group",
        "Splits",
        "Avg ± σ",
        "Dist. from best (avg)",
        "Max regret",
        "Regret next time (max)",
        "Coverage",
    ):
        table.add_column(col)
    for r in ranking:
        style = "bold green" if r["model_group_id"] == pick else ""
        table.add_row(
            str(r["model_group_id"]),
            str(r["n_splits_evaluated"]),
            f"{_fmt(r['avg_value'])} ± {_fmt(r['stddev_value'])}",
            _fmt(r["avg_distance_from_best"]),
            _fmt(r["max_regret"]),
            _fmt(r["max_regret_next_time"]),
            _fmt_share(coverage.get(r["model_group_id"])),
            style=style,
        )
    console.print(table)
    if common is None:
        _coverage_note([coverage.get(r["model_group_id"]) for r in ranking])

    st = Table(title="Selection rules — pick per rule", box=box.SIMPLE_HEAVY)
    st.add_column("Rule")
    st.add_column("Picked group")
    for s in strategies:
        style = "bold green" if s["rule"] == rule else ""
        st.add_row(s["rule"], str(s["model_group_id"]), style=style)
    console.print(st)

    if selected is not None:
        if selected["diverges"]:
            console.print(
                f"[yellow]⚠ audition pick (group {selected['audition_group']},"
                f" model {selected['audition_model']}) DIVERGES from leaderboard #1"
                f" (group {selected['leaderboard_group']},"
                f" model {selected['leaderboard_model']}).[/yellow]"
            )
        else:
            console.print(
                f"[green]audition pick and leaderboard #1 agree: group"
                f" {selected['audition_group']}, model"
                f" {selected['audition_model']}.[/green]"
            )


@app.command("retrainpredict")
def retrain_predict_command(
    ctx: typer.Context,
    model_group_id: int = typer.Argument(..., callback=natural_number),
    prediction_date: datetime = typer.Argument(..., callback=parse_date),
    project_path: Optional[pathlib.Path] = typer.Option(
        None,
        "--project-path",
        help="Artifact storage path. Omitted = the group's existing artifact root.",
    ),
) -> None:
    engine = get_pool(ctx)
    with _needs_estimator():
        retrain_and_predict(
            engine,
            model_group_id,
            prediction_date.date(),
            storage_dir=str(project_path) if project_path is not None else None,
        )
    console.print("[green]Retrain and predict completed.[/green]")


@contextmanager
def _needs_estimator() -> Iterator[None]:
    """Exit 2 with the reason when the command is asked about an imported model (#84)."""
    from triage.adapters.import_predictions import NoFittedEstimator

    try:
        yield
    except NoFittedEstimator as exc:
        _plot_fail(str(exc), 2)


def _read_cohort_query(path: "Optional[pathlib.Path]") -> Optional[str]:
    """Read a ``--cohort-query`` SQL file, failing loudly rather than scoring the wrong rows.

    A path rather than an inline string: a cohort query is multi-line SQL with quotes in it,
    and a shell-quoted one-liner is how it gets mangled (#10).
    """
    if path is None:
        return None
    if not path.exists():
        raise typer.BadParameter(f"--cohort-query file not found: {path}")
    sql = path.read_text().strip()
    if not sql:
        raise typer.BadParameter(f"--cohort-query file is empty: {path}")
    if "{as_of_date}" not in sql:
        raise typer.BadParameter(
            f"--cohort-query {path} must contain the {{as_of_date}} placeholder"
        )
    return sql


@app.command("predictlist")
def predictlist_command(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    as_of_date: datetime = typer.Argument(..., callback=parse_date),
    project_path: Optional[pathlib.Path] = typer.Option(
        None,
        "--project-path",
        help="Artifact storage path. Omitted = the model's existing artifact root.",
    ),
    cohort_query: Optional[pathlib.Path] = typer.Option(
        None,
        "--cohort-query",
        help="Path to a SQL file holding the PRODUCTION cohort to score over, overriding"
        " cohort_config.forward_query and the training cohort. Needs the {as_of_date}"
        " placeholder. Use it when the entities to score are not the ones the model"
        " trained on — an unplayed game, an open case (#10).",
    ),
) -> None:
    engine = get_pool(ctx)
    with _needs_estimator():
        predict_forward(
            engine,
            model_id,
            as_of_date.date(),
            storage_dir=str(project_path) if project_path is not None else None,
            cohort_query_template=_read_cohort_query(cohort_query),
        )
    console.print("[green]Prediction list generated.[/green]")


@app.command("score")
def score_command(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    prediction_date: Optional[datetime] = typer.Argument(
        None,
        help="Prediction date (YYYY-MM-DD). Omitted = today — so a cron/EventBridge line"
        " needs no date arithmetic.",
    ),
    project_path: Optional[pathlib.Path] = typer.Option(
        None,
        "--project-path",
        help="Artifact storage path. Omitted = the model's existing artifact root —"
        " so a bare cron line never scatters Parquets into the scheduler's CWD.",
    ),
    cohort_query: Optional[pathlib.Path] = typer.Option(
        None,
        "--cohort-query",
        help="Path to a SQL file holding the PRODUCTION cohort to score over, overriding"
        " cohort_config.forward_query and the training cohort. Needs the {as_of_date}"
        " placeholder. Use it when the entities to score are not the ones the model"
        " trained on — an unplayed game, an open case (#10).",
    ),
) -> None:
    """Forward-score a model (the ADR-0027 monitoring entrypoint; alias of predictlist).

    Safe to re-invoke: predictions are append-only (ADR-0006) and the run records
    purpose='forward_score' + the prediction date (ADR-0018). Schedule it with the
    operator's scheduler — cron locally, EventBridge→Batch in cloud (docs/monitoring.md).
    """
    when = (
        parse_date(prediction_date).date()
        if prediction_date is not None
        else datetime.now().date()
    )
    engine = get_pool(ctx)
    with _needs_estimator():
        predict_forward(
            engine,
            model_id,
            when,
            storage_dir=str(project_path) if project_path is not None else None,
            cohort_query_template=_read_cohort_query(cohort_query),
        )
    console.print(
        f"[green]Forward-scored model {model_id} at {when} (append-only).[/green]"
    )


def _import_parameters(values: Optional[List[str]]) -> dict[str, Any]:
    """``--param KEY=VALUE`` pairs. A value is kept as the text written: read as a number,
    the versions ``3.10`` and ``3.1`` would be one value, and one model group."""
    parameters: dict[str, Any] = {}
    for item in values or []:
        key, separator, raw = item.partition("=")
        if not separator or not key.strip():
            raise typer.BadParameter(f"--param {item!r}: write KEY=VALUE")
        parameters[key.strip()] = raw
    return parameters


@app.command("import-predictions")
def import_predictions_command(
    ctx: typer.Context,
    source: pathlib.Path = typer.Argument(
        ...,
        help="A .parquet file with the columns entity_id, as_of_date and score, or a"
        " .sql file whose query returns them from the project database (it runs"
        " read-only). An optional train_end_time column names the split of a row whose"
        " as_of_date two splits test.",
    ),
    model_group: str = typer.Option(
        ...,
        "--model-group",
        "-g",
        help="Name of the imported model group, one word (KumoRelational-large). It is"
        " listed as external.NAME.",
    ),
    experiment: Optional[str] = typer.Option(
        None,
        "--experiment",
        "-e",
        help="Hash of the Experiment the scores answer (a prefix is enough). Optional"
        " with --config.",
    ),
    config: Optional[str] = typer.Option(
        None,
        "--config",
        help="The Experiment's config YAML. Its evaluation and bias_config blocks are"
        " applied as triage run applies them. Without it the problem type's default"
        " metrics are computed and no bias metrics.",
    ),
    run: Optional[str] = typer.Option(
        None,
        "--run",
        help="The Run (id or prefix) whose splits and matrices the scores are"
        " registered on. Default: the Experiment's latest completed Run.",
    ),
    param: Optional[List[str]] = typer.Option(
        None,
        "--param",
        help="KEY=VALUE that describes the external model (its size, its library's"
        " version). Repeatable. The value is kept as text. The parameters are the"
        " group's hyperparameters: other values make another group.",
    ),
    require_complete: bool = typer.Option(
        False,
        "--require-complete",
        help="Refuse the file when a Cohort row of an imported date has no score."
        " Default: the model abstains on such rows and the counts are printed.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the result as JSON."),
) -> None:
    """Import the test scores of a model triage-pg did not train (#84).

    The scores are registered against an Experiment that already ran: one model group
    (external.NAME) with one model per split, under a Run of purpose 'import'. They are
    then evaluated in PostgreSQL on the Experiment's labels, so the leaderboard, audition,
    the bias metrics and the diagnostics that read scores and labels compare them with
    the models triage-pg trained. The commands that need the fitted estimator (triage
    score, retrainpredict, postmodel structure) refuse an imported model.

    Every row must be an (entity_id, as_of_date) of the Experiment's Cohort at a test
    date. triage-pg cannot check that the external model saw only data knowable before
    each as_of_date: assigning a row to a split is your claim.

    Importing the same group again appends Predictions (ADR-0006); every reader takes
    the latest score of a row. The file must score every row the group already holds,
    and what was computed from the earlier scores is deleted. A failed import writes
    nothing but its failed Run.
    """
    from triage.adapters.import_predictions import (
        ImportRefused,
        import_predictions,
        read_scores,
    )
    from triage.adapters.run import experiment_hash_for

    if experiment is None and config is None:
        raise typer.BadParameter("name the Experiment with --experiment or --config")
    config_data = load_experiment_config(config) if config is not None else None
    pool = get_pool(ctx)
    try:
        if experiment is not None:
            with pool.connection() as conn:
                experiment_hash = _resolve_experiment_hash(conn, experiment)
        else:
            experiment_hash = experiment_hash_for(config_data or {})
        try:
            result = import_predictions(
                pool,
                experiment_hash,
                model_group,
                read_scores(pool, source),
                reference_run_id=run,
                parameters=_import_parameters(param),
                experiment_config=config_data,
                require_complete=require_complete,
                source=str(source),
            )
        except ImportRefused as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1) from exc
    finally:
        pool.close()

    if as_json:
        console.print_json(json.dumps(result.as_json()))
        return
    console.print(
        f"[green]Imported {result.model_type} into experiment"
        f" {result.experiment_hash[:12]}…:[/green] {len(result.model_ids)} model(s),"
        f" {result.num_predictions} prediction(s), {result.num_evaluations}"
        f" evaluation(s), {result.num_bias_metrics} bias row(s). Model group"
        f" {result.model_group_id}, run {result.run_id[:8]}…, on the splits of run"
        f" {result.reference_run_id[:8]}…"
    )
    table = Table(box=box.SIMPLE_HEAVY)
    for column in ("Test date", "Train end", "Model", "Scored", "Abstained", "Cohort"):
        table.add_column(column)
    for d in result.dates:
        table.add_row(
            str(d.as_of_date),
            str(d.train_end_time),
            str(d.model_id),
            str(d.n_scored),
            str(d.n_abstained),
            str(d.n_cohort),
        )
    console.print(table)
    if any(d.n_scored < d.n_cohort for d in result.dates):
        console.print(
            "[yellow]The file does not score every Cohort row: the group abstains on"
            " the rest, and its top-k cuts rank fewer rows than the other groups'."
            f" Compare on the rows all groups scored: triage audition"
            f" {result.experiment_hash[:12]} --common-rows[/yellow]"
        )
    if result.num_stale_rows_removed:
        console.print(
            f"[yellow]Deleted {result.num_stale_rows_removed} evaluation, bias and"
            " diagnostic row(s) computed from the group's earlier scores. Run the"
            " postmodel commands again for the new ones.[/yellow]"
        )
    if result.skipped_test_dates:
        console.print(
            f"[yellow]{len(result.skipped_test_dates)} test date(s) of the covered"
            " splits have no row in the file.[/yellow]"
        )
    if config is None:
        console.print(
            "[dim]No --config: evaluated with the default metric set of the problem"
            f" type ({json.dumps(result.metric_config)}).[/dim]"
        )
    console.print(f"[dim]Next: triage leaderboard {result.experiment_hash[:12]}[/dim]")


def _print_feature_columns(config_data: Mapping[str, Any], pattern: str) -> None:
    """Show which feature columns a ``feature_groups.definitions`` glob resolves to.

    Matched through :func:`~triage.adapters.feature_groups.matches_globs` — the *same*
    predicate partitioning uses — so this can never report a set the run would disagree
    with. featurizer's own ``columns_matching`` is deliberately not used here: it matches
    the label only, while ours also matches the physical name.

    Needs no database: the manifest is built from the config alone.
    """
    from triage.adapters.feature_groups import matches_globs
    from triage.adapters.matrix import feature_labels
    from triage.adapters.feature_slices import featurizer_only

    feature_config = config_data.get("feature_config")
    if not feature_config:
        console.print("[red]feature_config block is required for --features.[/red]")
        raise typer.Exit(code=1)

    labels = feature_labels(featurizer_only(feature_config))
    matched = [c for c in labels if matches_globs(c, [pattern], labels=labels)]
    truncated = sum(1 for c in matched if c != labels[c])

    scope = (
        "feature columns" if pattern == "*" else f"of {len(labels)} match {pattern!r}"
    )
    console.print(
        f"\n[bold]{len(matched)}[/bold] {scope}"
        f"  ([yellow]{truncated}[/yellow] truncated)"
    )
    if not matched:
        console.print(
            "[yellow]Nothing matched.[/yellow] Globs are matched against each column's"
            " full label — run [cyan]--features '*'[/cyan] to see them all."
        )
        return

    for column in matched:
        label = labels[column]
        # A truncated name is a lossy view of the feature; show what it really is.
        if label != column:
            console.print(f"  {label}\n    [dim]→ {column}[/dim]")
        else:
            console.print(f"  {column}")


def _print_plan_notes(plan) -> None:
    """The fan-out breakdown, the truncation note, and the baseline pre-flight.

    Printed under the overview table because each is a *consequence* of it: the fan-out
    explains the run count, truncation explains why a glob might miss, and a baseline issue
    explains a run that would die partway through training.
    """
    if plan.feature_error:
        console.print(
            f"\n[yellow]Feature manifest could not be built:[/yellow] {plan.feature_error}"
            "\n[dim]Split and grid numbers above are still exact; the feature column count,"
            " the fan-out and the baseline check are not available.[/dim]"
        )
    for warning in plan.warnings:
        console.print(f"[yellow]note:[/yellow] {warning}")

    if plan.n_truncated_columns:
        console.print(
            f"[dim]{plan.n_truncated_columns} feature name(s) exceed PostgreSQL's 63-byte cap"
            " and are hash-truncated — globs still match the full label"
            " ([cyan]--features '*'[/cyan] shows both).[/dim]"
        )

    if len(plan.subsets) > 1:
        fan = Table(title="Feature-group fan-out", box=box.SIMPLE_HEAVY)
        fan.add_column("Run")
        fan.add_column("Groups")
        fan.add_column("Columns", justify="right")
        fan.add_column("Models", justify="right")
        for subset in plan.subsets:
            fan.add_row(
                subset.label,
                ", ".join(subset.group_names),
                str(subset.n_columns),
                str(plan.grid_size * plan.n_splits),
            )
        console.print(fan)

    if plan.baseline_issues:
        lines = []
        for issue in plan.baseline_issues:
            name = issue.class_path.rsplit(".", 1)[-1]
            if issue.detail or issue.positional:
                lines.append(f"[red]{name}[/red] {issue.detail or issue.positional}")
            else:
                lines.append(
                    f"[red]{name}[/red] pins {', '.join(issue.missing)} —"
                    f" absent from run [magenta]{issue.subset_label}[/magenta]"
                )
        console.print(
            Panel.fit(
                "\n".join(lines)
                + "\n\n[dim]These estimators select their own feature columns. A fan-out that"
                " drops the group holding a column selected by name fails that run with"
                " BaselineFeatureNotInMatrix, after its matrix is built. A column selected by"
                " position becomes another column, with no error. Keep the column in every"
                " run: list its group in feature_groups.always, or narrow the"
                " strategies.[/dim]",
                title="[red]Baseline pre-flight[/red]",
            )
        )


def _print_data_estimate(
    ctx: typer.Context, config_data: Mapping[str, Any], max_dates: Optional[int]
) -> None:
    """Count what cohort + labels would produce, per as_of_date, against the live database."""
    from triage.adapters.preflight import estimate_data

    pool = get_pool(ctx)
    try:
        estimate = estimate_data(pool, config_data, max_dates=max_dates)
    except Exception as exc:
        console.print(f"[red]Estimate failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        pool.close()

    cohort_by_date = {c.as_of_date: c.entities for c in estimate.cohort}
    mean_header = {
        "classification": "base rate",
        "survival": "event rate",
    }.get(estimate.problem_type, "mean target")

    table = Table(
        title=f"Data estimate ({len(estimate.cohort)} as_of_date(s))",
        box=box.SIMPLE_HEAVY,
    )
    table.add_column("as_of_date")
    table.add_column("timespan")
    table.add_column("cohort", justify="right")
    table.add_column("labels", justify="right")
    table.add_column("labeled", justify="right")
    table.add_column(mean_header, justify="right")
    for label in estimate.labels:
        table.add_row(
            label.as_of_date.isoformat(),
            label.label_timespan,
            f"{cohort_by_date.get(label.as_of_date, 0):,}",
            f"{label.entities:,}",
            f"{label.labeled:,}",
            "—" if label.outcome_mean is None else f"{label.outcome_mean:.4f}",
        )
    console.print(table)
    console.print(
        f"[cyan]cohort rows:[/cyan] {estimate.cohort_total:,}"
        f"   [cyan]label rows:[/cyan] {estimate.label_total:,}"
        + (
            f"   [yellow](sampled: first {max_dates} as_of_date(s), not a total)[/yellow]"
            if max_dates
            else ""
        )
    )


@app.command("analyze-config")
def analyze_config(
    ctx: typer.Context,
    config: str = typer.Argument(..., help="Experiment config to inspect."),
    plot: Optional[pathlib.Path] = typer.Option(
        None,
        "--plot",
        help="Also render the temporal cross-validation blocks to this image file"
        " (format from the extension: .png/.svg/.pdf) — Timechop's train/test"
        " matrices, as_of dates and label windows across time, one panel per split.",
    ),
    features: Optional[str] = typer.Option(
        None,
        "--features",
        metavar="GLOB",
        help="Show which feature columns a glob resolves to, using the same rule as"
        " feature_groups.definitions (matched against each column's full label as well"
        " as its physical name). Use --features '*' to list them all. Needs no database.",
    ),
    estimate: bool = typer.Option(
        False,
        "--estimate",
        help="Also count what the cohort and label queries would produce — entities per"
        " as_of_date, labeled rows, and the base rate. Runs one query per as_of_date"
        " against the database; everything else needs no database.",
    ),
    estimate_dates: int = typer.Option(
        0,
        "--estimate-dates",
        metavar="N",
        help="With --estimate, sample only the first N as_of_dates instead of all of them.",
    ),
) -> None:
    """Inspect an experiment config: the plan it implies, and optionally the data behind it.

    Everything except ``--estimate`` is derived from the config alone, with no database —
    splits from timechop, feature columns from featurizer's planner, the fan-out from the same
    subset builder the run uses, and the model count as their product.
    """
    from triage.adapters.preflight import plan_experiment

    config_data = load_experiment_config(config)
    temporal = config_data.get("temporal_config")
    if not temporal:
        console.print("[red]temporal_config block is required.[/red]")
        raise typer.Exit(code=1)
    _exit_on_bad_problem_blocks(config_data)

    try:
        plan = plan_experiment(config_data)
    except Exception as exc:
        console.print(f"[red]Cannot plan this config:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    label_config = config_data.get("label_config", {})
    cohort_config = config_data.get("cohort_config", {})

    table = Table(title="Experiment Overview", box=box.SIMPLE_HEAVY)
    table.add_column("Statistic")
    table.add_column("Value", justify="right")
    table.add_row("Config Version", config_data.get("config_version", CONFIG_VERSION))
    if config_data.get("problem_type"):
        table.add_row("Problem type", str(config_data["problem_type"]))
    table.add_row(
        "Feature columns",
        "unknown" if plan.n_feature_columns is None else str(plan.n_feature_columns),
    )
    table.add_row("Cohorts", "1" if cohort_config else "Default (labels-driven)")
    table.add_row("Temporal splits", str(plan.n_splits))
    table.add_row("Distinct as_of dates", str(plan.n_as_of_dates))
    table.add_row("Label timespans", ", ".join(plan.label_timespans) or "—")
    # Matrices are the one count a fan-out does NOT multiply — subsets are column projections
    # of the same Parquet, so say "train + test" rather than leave the reader to assume.
    table.add_row(
        "Matrices to build",
        f"{plan.n_matrices}  [dim]({plan.n_splits} train + {plan.n_splits} test)[/dim]",
    )
    if plan.grid_size:
        table.add_row("Model grid size", str(plan.grid_size))
        table.add_row("Model groups", str(plan.n_model_groups))
    table.add_row("Feature-group runs", str(plan.n_runs))
    # The number the whole command exists to produce: grid × splits × runs. Reading the two
    # factors off separate rows and multiplying them by hand is exactly what people got wrong.
    table.add_row("[bold]Models to be trained[/bold]", f"[bold]{plan.n_models}[/bold]")

    console.print(table)
    _print_plan_notes(plan)

    label_panel = Panel.fit(
        f"[cyan]Label name:[/cyan] {label_config.get('name', 'default')}\n"
        f"[cyan]Description:[/cyan] {short_description(label_config.get('description'))}\n"
        f"[cyan]SQL:[/cyan] {describe_sql_block(label_config)}",
        title="Label Configuration",
    )
    console.print(label_panel)

    cohort_panel = Panel.fit(
        f"[cyan]Cohort name:[/cyan] {cohort_config.get('name', 'all_entities')}\n"
        f"[cyan]SQL:[/cyan] {describe_sql_block(cohort_config)}",
        title="Cohort Configuration",
    )
    console.print(cohort_panel)

    if features is not None:
        _print_feature_columns(config_data, features)

    if estimate:
        _print_data_estimate(ctx, config_data, estimate_dates or None)

    if plot is not None:
        # Lazy import: matplotlib/plotly load only when a plot is actually requested.
        # Dispatch by extension — .html gives the interactive (plotly) view, everything else a
        # static image (matplotlib).
        from triage.adapters.temporal import TemporalConfig

        # The SAME canonicalized kwargs the run feeds timechop — a plot drawn from the raw
        # YAML would picture a schedule the run does not use.
        chopper = Timechop(
            **TemporalConfig.model_validate(temporal).to_timechop_kwargs()
        )
        if plot.suffix.lower() == ".html":
            from triage.component.timechop.plotting import visualize_chops_plotly

            visualize_chops_plotly(chopper, save_target=str(plot))
        else:
            from triage.component.timechop.plotting import visualize_chops

            visualize_chops(chopper, save_target=str(plot))
        console.print(f"[green]Temporal validation plot saved to[/green] {plot}")


#: Exit codes of ``triage check leakage``.
_LEAKAGE_CLEAN, _LEAKAGE_FOUND, _LEAKAGE_COULD_NOT_RUN = 0, 1, 2


def _parse_check_dates(value: Optional[str]) -> Optional[list[Any]]:
    """``--dates 2015-01-01,2015-07-01`` → dates; ``None`` → every date."""
    if value is None:
        return None
    return [
        parse_date(part.strip()).date() for part in value.split(",") if part.strip()
    ]


def _print_leakage_report(report: LeakageReport) -> None:
    """One table per component, one row per date (and timespan), then what was not checked."""
    by_key: Dict[tuple[str, Any, Any], Finding] = {
        (f.component, f.as_of_date, f.label_timespan): f for f in report.findings
    }
    for component, what in (
        ("cohort", "entities added or removed"),
        ("labels", "label rows that appear, disappear or change"),
        ("features", "feature rows that differ, and the columns that moved"),
    ):
        table = Table(title=f"{component} — {what}", box=box.SIMPLE_HEAVY)
        table.add_column("as_of_date")
        if component == "labels":
            table.add_column("label timespan")
        table.add_column("result")
        keys: list[tuple[Any, Optional[str]]] = (
            list(report.label_checks)
            if component == "labels"
            else [(d, None) for d in report.dates_checked]
        )
        for as_of_date, timespan in keys:
            finding = by_key.get((component, as_of_date, timespan))
            if finding is None:
                result = "[green]ok[/green]"
            else:
                result = (
                    f"[red]{finding.n_entities} differ[/red]"
                    f" (+{finding.added} −{finding.removed} ~{finding.changed})"
                )
                if finding.columns:
                    names = [name for name, _ in finding.columns]
                    result += ": " + ", ".join(names[:5])
                    if len(names) > 5:
                        result += f" (+{len(names) - 5} more columns)"
            row = [as_of_date.isoformat()]
            if component == "labels":
                row.append(str(timespan))
            table.add_row(*row, result)
        console.print(table)
    if report.not_checked:
        console.print("[yellow]Not checked:[/yellow]")
        for item in report.not_checked:
            label = (
                f"{item.relation} (Source {item.source})"
                if item.source
                else item.relation
            )
            console.print(f"  {label}: {item.reason}")


@check_app.command("leakage")
def check_leakage_command(
    ctx: typer.Context,
    config: str = typer.Argument(..., help="Experiment config YAML to check."),
    dates: Optional[str] = typer.Option(
        None,
        "--dates",
        metavar="D1,D2",
        help="Check only these as_of_dates (YYYY-MM-DD, comma-separated). Default: every"
        " as_of_date of the temporal_config.",
    ),
    json_path: Optional[pathlib.Path] = typer.Option(
        None,
        "--json",
        metavar="PATH",
        help="Also write the full report to PATH as JSON.",
    ),
    dbfile: Optional[pathlib.Path] = typer.Option(
        None,
        "--dbfile",
        "-d",
        help="YAML file with the project database connection (else the usual"
        " resolution: database.yaml, DATABASE_URL, PG*).",
    ),
) -> None:
    """Does the cohort, label or feature definition read data it should not know yet?

    For every as_of_date t, builds the cohort, labels and features on all data, then deletes
    the rows of the declared Sources known after the cut that must not matter and builds
    them again: cohort at t (rows known after t), features at t (event rows known on or
    after t), labels at (t, timespan) (rows known on or after t + timespan). Any difference
    is reported with its date, entities and, for features, column names.

    The check never commits. It runs on one connection inside one transaction that always
    ends in ROLLBACK, so other sessions never see the deletes, and it compares every
    Source's fingerprint before and after. It needs DELETE privilege on the Sources that
    declare a knowledge_date_column; Sources without one, and tables the queries read but
    the config does not declare, are listed as not checked.

    Exit codes: 0 no differences; 1 differences found (leakage); 2 the check could not run.
    """
    from triage.diagnostics.leakage import LeakageCheckError, check_leakage

    try:
        db_url = resolve_db_url(dbfile) if dbfile else require_db_url(ctx)
        config_data = load_experiment_config(config)
        report = check_leakage(db_url, config_data, _parse_check_dates(dates))
    except (LeakageCheckError, typer.BadParameter, OSError, yaml.YAMLError) as exc:
        console.print(f"[red]The leakage check could not run:[/red] {exc}")
        raise typer.Exit(code=_LEAKAGE_COULD_NOT_RUN) from exc
    except Exception as exc:
        # Exit 1 means "leakage found", so an unexpected crash must not fall through to
        # Typer's default exit code. Log the traceback, then exit 2.
        logger.exception(f"triage check leakage failed on {config}")
        console.print(f"[red]The leakage check could not run:[/red] {exc}")
        raise typer.Exit(code=_LEAKAGE_COULD_NOT_RUN) from exc

    _print_leakage_report(report)
    code = _LEAKAGE_FOUND if report.leakage_found else _LEAKAGE_CLEAN
    if json_path is not None:
        try:
            json_path.write_text(json.dumps(report.to_dict(), indent=2) + "\n")
        except OSError as exc:
            console.print(
                f"[red]Could not write the report to {json_path}:[/red] {exc}"
            )
            raise typer.Exit(code=_LEAKAGE_COULD_NOT_RUN) from exc
        console.print(f"Report written to {json_path}")
    status = (
        f"[red]leakage found in {len(report.findings)} check(s)[/red]"
        if report.leakage_found
        else "[green]no differences[/green]"
    )
    console.print(
        f"Checked {len(report.dates_checked)} as_of_date(s) in {report.elapsed_s:.1f}s:"
        f" {status} (exit {code})."
    )
    raise typer.Exit(code=code)


@check_app.command("metrics")
def check_metrics_command(
    ctx: typer.Context,
    model: Optional[int] = typer.Option(
        None, "--model", callback=_optional_natural, help="Audit one model."
    ),
    group: Optional[int] = typer.Option(
        None,
        "--group",
        callback=_optional_natural,
        help="Audit a model group's models.",
    ),
    experiment: Optional[str] = typer.Option(
        None,
        "--experiment",
        help="Audit an Experiment's models (an experiment_hash or a unique prefix).",
    ),
    tolerance: float = typer.Option(
        1e-9, "--tolerance", help="The largest absolute gap that passes."
    ),
    json_path: Optional[pathlib.Path] = typer.Option(
        None, "--json", metavar="PATH", help="Also write the report to PATH as JSON."
    ),
) -> None:
    """Do the stored metrics match a second implementation?

    Recomputes every stored evaluation of the models with scikit-learn, numpy or
    scikit-survival, over the rows the in-database metric read, and prints per metric the
    rows checked, the largest gap and its row. A metric with no second implementation is
    listed as not audited and never counts as passed.

    Exit codes: 0 every audited row within the tolerance; 1 a gap above it, or nothing
    could be audited; 2 bad input or the audit could not run.
    """
    import psycopg

    from triage.diagnostics.metric_audit import audit, models_in_scope

    if tolerance < 0:
        console.print("[red]--tolerance must be 0 or more.[/red]")
        raise typer.Exit(code=2)
    try:
        with connection_pool(require_db_url(ctx)) as pool:
            ids = models_in_scope(pool, model=model, group=group, experiment=experiment)
            report = audit(pool, ids, tolerance)
        if json_path is not None:
            json_path.write_text(json.dumps(report.to_dict(), indent=2, default=str))
    # ValueError: NotFoundError, no scope or two, an ambiguous prefix
    except (ValueError, psycopg.Error, OSError) as exc:
        console.print(f"[red]The metric audit could not run:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    except Exception as exc:
        # Exit 1 means "a metric disagrees", so a crash must not fall through to it.
        logger.exception("triage check metrics failed")
        console.print(f"[red]The metric audit could not run:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    table = Table(
        title=f"{len(ids)} model(s), tolerance {tolerance:g}", box=box.SIMPLE_HEAVY
    )
    for col in ("metric", "checked", "failed", "largest gap", "worst row"):
        table.add_column(col)
    for m in report.metrics:
        w = m.worst
        where = (
            "—"
            if w is None
            else f"model {w.model_id} · {w.split_kind} · {w.as_of_date}"
            + (f" · {w.parameter}" if w.parameter else "")
            + (f" · subset {w.subset_hash[:8]}" if w.subset_hash else "")
            + f" · stored {_fmt(w.stored, 6)} vs {_fmt(w.recomputed, 6)}"
        )
        table.add_row(
            m.metric,
            str(m.checked),
            f"[red]{m.failed}[/red]" if m.failed else "0",
            f"{m.max_gap:.3g}",
            where,
        )
    console.print(table)
    for n in report.not_audited:
        console.print(
            f"[dim]not audited: {n.metric} ({n.rows} row(s)) — {n.reason}[/dim]"
        )
    if report.checked == 0:
        console.print("[red]No stored metric could be audited.[/red]")
    elif report.passed:
        console.print(f"[green]{report.checked} stored value(s) match.[/green]")
    else:
        failed = sum(m.failed for m in report.metrics)
        console.print(
            f"[red]{failed} of {report.checked} stored value(s) differ by more than"
            f" {tolerance:g}.[/red]"
        )
    raise typer.Exit(code=0 if report.passed else 1)


@check_app.command("history")
def check_history_command(
    ctx: typer.Context,
    config: str = typer.Argument(..., help="Experiment config YAML to check."),
    as_of: Optional[list[str]] = typer.Option(
        None,
        "--as-of",
        metavar="DATE",
        help="Render the history_query at this as_of_date (YYYY-MM-DD); repeatable."
        " Default: the last test as_of_date of the temporal_config.",
    ),
    json_path: Optional[pathlib.Path] = typer.Option(
        None, "--json", metavar="PATH", help="Also write the report to PATH as JSON."
    ),
    dbfile: Optional[pathlib.Path] = typer.Option(
        None,
        "--dbfile",
        "-d",
        help="YAML file with the project database connection (else the usual"
        " resolution: database.yaml, DATABASE_URL, PG*).",
    ),
) -> None:
    """Is the target-history series complete on the calendar?

    Renders the config's history_query at the given dates, places each row on the
    history_period grid the matrix build uses, and reports the series with missing periods,
    the rows whose period is off the grid or at/after the as_of_date, and the entities with
    the most gaps. Builds nothing and writes nothing.

    Exit codes: 0 clean; 1 gaps or off-grid rows found; 2 the check could not run.
    """
    from triage.diagnostics.history_check import HistoryCheckError, check_history

    try:
        db_url = resolve_db_url(dbfile) if dbfile else require_db_url(ctx)
        config_data = load_experiment_config(config)
        dates = _parse_check_dates(",".join(as_of)) if as_of else None
        with connection_pool(db_url) as pool:
            report = check_history(pool, config_data, dates)
    except (HistoryCheckError, typer.BadParameter, OSError, yaml.YAMLError) as exc:
        console.print(f"[red]The history check could not run:[/red] {exc}")
        raise typer.Exit(code=2) from exc
    except Exception as exc:
        # Exit 1 means "gaps found", so an unexpected crash must not fall through to it.
        logger.exception(f"triage check history failed on {config}")
        console.print(f"[red]The history check could not run:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    dates_txt = ", ".join(d.isoformat() for d in report.as_of_dates)
    console.print(
        f"history_period {report.history_period!r}, width {report.width},"
        + f" as_of_date(s) {dates_txt}"
    )
    summary = Table(box=box.SIMPLE_HEAVY)
    summary.add_column("check")
    summary.add_column("count", justify="right")
    summary.add_row("series (entity × as_of_date)", f"{report.n_series:,}")
    summary.add_row("series with missing periods", f"{report.n_series_with_gaps:,}")
    summary.add_row("missing periods in all", f"{report.n_gaps:,}")
    summary.add_row("rows off the period grid", f"{report.n_misaligned:,}")
    summary.add_row("rows at or after the as_of_date", f"{report.n_leaked:,}")
    console.print(summary)
    if report.worst_entities:
        worst = Table(title="entities with the most missing periods", box=box.SIMPLE)
        worst.add_column("entity_id", justify="right")
        worst.add_column("missing", justify="right")
        worst.add_column("present", justify="right")
        for row in report.worst_entities:
            worst.add_row(
                str(row["entity_id"]), str(row["n_gaps"]), str(row["n_present"])
            )
        console.print(worst)
    if report.misaligned_examples:
        off = Table(title="rows that cannot be placed", box=box.SIMPLE)
        for col in (
            "entity_id",
            "as_of_date",
            "period",
            "nearest grid date",
            "problem",
        ):
            off.add_column(col)
        for row in report.misaligned_examples:
            off.add_row(
                str(row["entity_id"]),
                str(row["as_of_date"]),
                str(row["period"]),
                str(row["nearest_grid_date"] or "—"),
                str(row["problem"]),
            )
        console.print(off)
    if report.n_series_with_gaps and not report.n_misaligned and not report.n_leaked:
        console.print(
            "Return a row for every period, zeros included, or set"
            + " fill_missing_periods: zero."
            + (
                f" (fill_missing_periods is {report.fill_missing_periods!r} in this config.)"
                if report.fill_missing_periods
                else ""
            )
        )
    if json_path is not None:
        try:
            json_path.write_text(json.dumps(report.to_dict(), indent=2) + "\n")
        except OSError as exc:
            console.print(
                f"[red]Could not write the report to {json_path}:[/red] {exc}"
            )
            raise typer.Exit(code=2) from exc
    raise typer.Exit(code=0 if report.clean else 1)


@db_app.command("upgrade")
def db_upgrade(
    ctx: typer.Context,
    revision: str = typer.Option(
        "head",
        "--revision",
        "-r",
        help="Target schema revision (default head).",
    ),
) -> None:
    upgrade_db(revision=revision, dburl=require_db_url(ctx))
    console.print("[green]Database upgraded.[/green]")


@db_app.command("downgrade")
def db_downgrade(
    ctx: typer.Context,
    revision: str = typer.Option(
        "-1", "--revision", "-r", help="Schema revision to downgrade to."
    ),
) -> None:
    downgrade_db(revision=revision, dburl=require_db_url(ctx))
    console.print("[green]Database downgraded.[/green]")


@db_app.command("stamp")
def db_stamp(
    ctx: typer.Context,
    revision: str = typer.Argument(..., help="Revision to stamp the DB with."),
) -> None:
    stamp_db(revision=revision, dburl=require_db_url(ctx))
    console.print("[green]Database stamped.[/green]")


@db_app.command("history")
def db_history_command(ctx: typer.Context) -> None:
    db_history(dburl=require_db_url(ctx))


@db_app.command("up")
def db_up_command(
    password: bool = typer.Option(
        False,
        "--password",
        help="Prompt for a password when provisioning the container.",
    ),
) -> None:
    inspect = subprocess.run(
        [
            "docker",
            "container",
            "inspect",
            "-f",
            "{{.State.Status}}",
            "triage_db",
        ],
        capture_output=True,
        text=True,
    )

    if inspect.returncode != 0:
        console.print("[yellow]Provisioning new Postgres container...[/yellow]")
        if DEFAULT_DATABASE_FILE.exists():
            console.print(
                "[red]database.yaml already exists; refusing to overwrite.[/red]"
            )
            raise typer.Exit(1)
        db_password = ""
        if password:
            db_password = typer.prompt(
                "Enter a password for your new database user", hide_input=True
            )
        run = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "-p",
                "5432:5432",
                "-e",
                "POSTGRES_HOST=0.0.0.0",
                "-e",
                "POSTGRES_USER=triage_user",
                "-e",
                "POSTGRES_PORT=5432",
                "-e",
                f"POSTGRES_PASSWORD={db_password}",
                "-e",
                "POSTGRES_DB=triage",
                "-v",
                "triage-db-data:/var/lib/postgresql/data",
                "--name",
                "triage_db",
                "postgres:12",
            ],
            capture_output=True,
            text=True,
        )
        if run.returncode != 0:
            console.print(f"[red]Docker run failed: {run.stderr}[/red]")
            raise typer.Exit(1)
        config = {
            "host": "0.0.0.0",
            "user": "triage_user",
            "pass": db_password,
            "port": 5432,
            "db": "triage",
        }
        DEFAULT_DATABASE_FILE.write_text(yaml.dump(config))
        console.print(
            "[green]Database created. Credentials written to database.yaml.[/green]"
        )
    elif "running" in inspect.stdout:
        console.print("[green]triage_db container is already running.[/green]")
    else:
        console.print("[yellow]Starting existing triage_db container.[/yellow]")
        subprocess.run(["docker", "start", "triage_db"], check=True)


@source_app.command("register")
def source_register(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Source name used in configs."),
    relation: str = typer.Option(
        ...,
        "--relation",
        "-r",
        help="Schema-qualified relation the source points at, e.g. semantic.events.",
    ),
    knowledge_date_column: Optional[str] = typer.Option(
        None,
        "--knowledge-date-column",
        "-k",
        help="Column used for the advisory max() fingerprint.",
    ),
    description: Optional[str] = typer.Option(None, "--description"),
    role: Optional[str] = typer.Option(
        None,
        "--role",
        help="Source role: 'entity' (one-row-per-entity attributes) or 'event'.",
    ),
) -> None:
    """Declare a source table (idempotent)."""
    engine = get_pool(ctx)
    register_source(
        engine,
        name,
        relation,
        knowledge_date_column=knowledge_date_column,
        description=description,
        role=role,
    )
    console.print(f"[green]Source '{name}' registered -> {relation}[/green]")


@source_app.command("bump")
def source_bump(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Registered source to pin."),
    version_label: Optional[str] = typer.Option(
        None,
        "--version",
        "-v",
        help="Version label for this load (default: UTC timestamp).",
    ),
) -> None:
    """Record a new version pin after a data load."""
    engine = get_pool(ctx)
    label = bump_source(engine, name, version_label)
    console.print(f"[green]Source '{name}' pinned at '{label}'.[/green]")


@source_app.command("list")
def source_list(ctx: typer.Context) -> None:
    """List sources with their current pins (unpinned sources are volatile)."""
    engine = get_pool(ctx)
    sources = list_sources(engine)
    if not sources:
        console.print("[yellow]No sources registered.[/yellow]")
        return
    table = Table(title="Declared Sources", box=box.SIMPLE_HEAVY)
    table.add_column("Source")
    table.add_column("Relation")
    table.add_column("Current pin")
    table.add_column("Pinned at")
    for source in sources:
        pin = source["version_label"] or "[red]UNPINNED (volatile)[/red]"
        pinned_at = str(source["registered_at"]) if source["registered_at"] else ""
        table.add_row(source["source_name"], source["relation"], pin, pinned_at)
    console.print(table)


@source_app.command("show")
def source_show(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Source to inspect."),
) -> None:
    """Show a source's registration, current pin, and drift status."""
    engine = get_pool(ctx)
    source = get_source(engine, name)
    if source is None:
        console.print(f"[red]Source '{name}' is not registered.[/red]")
        raise typer.Exit(code=1)
    drifted = check_drift(engine, name)
    body = "\n".join(f"[cyan]{key}:[/cyan] {value}" for key, value in source.items())
    if drifted:
        body += "\n[red]DRIFT: data changed since the current pin.[/red]"
    console.print(Panel.fit(body, title=f"Source: {name}"))


def _registry_pool_from_env():
    """Open a pool on the registry control plane (``TRIAGE_REGISTRY_URL``) — fail fast."""
    from triage import project_lifecycle

    try:
        url = project_lifecycle.registry_url_from_env()
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    return url, connection_pool(url)


@project_app.command("create")
def project_create(
    slug: str = typer.Argument(
        ..., help="url-safe id; also names the per-project database (ADR-0002)."
    ),
    display_name: Optional[str] = typer.Option(
        None, "--display-name", help="Human-facing name (defaults to the slug)."
    ),
    database_name: Optional[str] = typer.Option(
        None, "--database-name", help="Target database name (defaults to the slug)."
    ),
    owner: Optional[str] = typer.Option(
        None,
        "--owner",
        help=(
            "Existing PG role to grant the database and hand matview ownership to"
            " (the cloud profile's per-project IAM login). Omit for the local profile."
        ),
    ),
    data_schema: list[str] = typer.Option(
        [],
        "--data-schema",
        help=(
            "Data schema to create in the fresh database and grant to --owner alongside"
            " triage (repeatable: --data-schema raw --data-schema clean). Whatever names"
            " you use — triage imposes no convention. Requires --owner."
        ),
    ),
) -> None:
    """Create a project end-to-end: registry row → CREATE DATABASE → triage schema (head).

    Needs TRIAGE_REGISTRY_URL (the control plane) and a maintenance connection —
    TRIAGE_MAINT_URL, else the registry cluster's 'postgres' database (ADR-0002).

    With --owner, also applies the cloud-runbook §4.4 grants: database + schema + table
    privileges, default privileges for future objects, and OWNERSHIP of every matview in
    the triage schema (REFRESH is owner-only in PostgreSQL — no grant can substitute).
    --data-schema extends the same grant body to your own schemas, creating them in the
    fresh database, so loading data needs no hand-grant afterwards.
    """
    from triage import project_lifecycle

    if data_schema and not owner:
        raise typer.BadParameter(
            "--data-schema grants privileges to the --owner role; pass --owner too"
            " (without it there is no role to grant the schemas to)."
        )
    registry_url, pool = _registry_pool_from_env()
    try:
        maint_url = project_lifecycle.maintenance_url(registry_url)
        project = project_lifecycle.create_project(
            pool,
            slug=slug,
            maint_url=maint_url,
            display_name=display_name,
            database_name=database_name,
            owner=owner,
            data_schemas=data_schema,
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    finally:
        pool.close()
    schemas_note = (
        f" Data schemas created + granted: [cyan]{', '.join(data_schema)}[/cyan]."
        if data_schema
        else ""
    )
    granted = (
        f" Role [cyan]{owner}[/cyan] granted + owns the triage matviews.{schemas_note}"
        if owner
        else ""
    )
    console.print(
        f"[green]Project '{project['slug']}' created:[/green] database"
        f" [cyan]{project['database_name']}[/cyan] provisioned + triage schema at head."
        f"{granted}"
        " Run experiments against it with PG*/DATABASE_URL pointed at that database."
    )


@project_app.command("grant")
def project_grant(
    slug: str = typer.Argument(..., help="Project whose database to (re-)grant."),
    owner: str = typer.Option(
        ...,
        "--owner",
        help="Existing PG role to grant the database and hand matview ownership to.",
    ),
    data_schema: list[str] = typer.Option(
        [],
        "--data-schema",
        help=(
            "Also (re-)grant this existing data schema to --owner (repeatable). Fails"
            " loud if the schema does not exist — this is the repair tool, and a typo"
            " must not silently provision an empty schema."
        ),
    ),
) -> None:
    """Re-apply the per-project role grants + matview ownership (cloud-runbook §4.4).

    Idempotent, and the right repair after a migration that drops+recreates a matview:
    ownership resets to whoever ran the migration, so REFRESH starts failing (non-fatally,
    which is why it goes unnoticed — the leaderboard just quietly stops updating).
    """
    from triage import project_lifecycle, registry
    from triage.util.db import swap_dbname

    registry_url, pool = _registry_pool_from_env()
    try:
        project = registry.get_project(pool, slug)
        if project is None:
            console.print(f"[red]no registry project with slug '{slug}'[/red]")
            raise typer.Exit(code=1)
        db_name = project["database_name"]
        maint_url = project_lifecycle.maintenance_url(registry_url)
        project_url = swap_dbname(maint_url, db_name)
        statements = project_lifecycle.grant_project_role(
            project_url,
            owner=owner,
            database_name=db_name,
            data_schemas=data_schema,
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    finally:
        pool.close()
    for statement in statements:
        console.print(f"  [dim]{statement}[/dim]")
    schemas_note = (
        f" incl. data schemas [cyan]{', '.join(data_schema)}[/cyan]"
        if data_schema
        else ""
    )
    console.print(
        f"[green]Granted[/green] [cyan]{owner}[/cyan] on [cyan]{db_name}[/cyan]"
        f" ({len(statements)} statements{schemas_note})."
    )


@project_app.command("drop")
def project_drop(
    slug: str = typer.Argument(..., help="Project to tear down."),
    confirm: str = typer.Option(
        ...,
        "--confirm",
        help="Repeat the slug exactly to confirm the irreversible DROP DATABASE.",
    ),
) -> None:
    """DROP the project's database (WITH FORCE) and tombstone its registry row (ADR-0002)."""
    from triage import project_lifecycle

    registry_url, pool = _registry_pool_from_env()
    try:
        maint_url = project_lifecycle.maintenance_url(registry_url)
        project = project_lifecycle.drop_project(
            pool, slug=slug, confirm=confirm, maint_url=maint_url
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    finally:
        pool.close()
    console.print(
        f"[green]Project '{project['slug']}' dropped[/green] — database"
        f" [cyan]{project['database_name']}[/cyan] removed; registry row kept as a"
        f" tombstone (dropped_at {project['dropped_at']})."
    )


@project_app.command("list")
def project_list(
    show_all: bool = typer.Option(
        False, "--all", help="Include archived and dropped projects."
    ),
) -> None:
    """List registry projects (active only by default)."""
    from triage import registry as registry_module

    _, pool = _registry_pool_from_env()
    try:
        projects = registry_module.list_projects(pool, include_archived=show_all)
    finally:
        pool.close()
    if not projects:
        console.print("[yellow]No projects registered.[/yellow]")
        return
    table = Table(title="Registry projects", box=box.SIMPLE_HEAVY)
    table.add_column("Slug")
    table.add_column("Display name")
    table.add_column("Database")
    table.add_column("Status")
    table.add_column("Created")
    for p in projects:
        table.add_row(
            p["slug"],
            p["display_name"],
            p["database_name"],
            p["status"],
            str(p["created_at"].date()),
        )
    console.print(table)


@runs_app.command("status")
def runs_status(
    ctx: typer.Context,
    run_id: Optional[str] = typer.Option(
        None, "--run-id", help="Check one run (default: every run with a Batch job id)."
    ),
    all_pending: bool = typer.Option(
        False, "--all-pending", help="Only runs still marked 'started'."
    ),
    region: Optional[str] = typer.Option(
        None, "--region", help="AWS region (default: $AWS_REGION)."
    ),
) -> None:
    """Poll AWS Batch for cloud runs and backfill terminal state onto triage.runs.

    A Batch job that died hard (container OOM, spot reclaim) never marks its own run row,
    leaving status='started' forever. This polls describe_jobs: a FAILED job whose run is
    still 'started' is marked 'failed' with the Batch statusReason; everything else is
    reported read-only (a healthy job updates its own row from inside the container).
    """
    from triage.profiles.execution import batch_job_status

    aws_region = region or os.environ.get("AWS_REGION")
    if not aws_region:
        raise typer.BadParameter(
            "no AWS region — pass --region or set AWS_REGION (cloud-profile-spec §5)"
        )
    engine = get_pool(ctx)
    sql = (
        "select run_id, experiment_hash, status, batch_job_id, started_at"
        " from triage.runs where batch_job_id is not null"
    )
    params: Dict[str, Any] = {}
    if run_id:
        sql += " and run_id = %(r)s"
        params["r"] = run_id
    if all_pending:
        sql += " and status = 'started'"
    sql += " order by started_at desc"
    with engine.connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    if not rows:
        console.print("[yellow]No cloud runs with a Batch job id matched.[/yellow]")
        return

    table = Table(title="Cloud runs — AWS Batch status", box=box.SIMPLE_HEAVY)
    table.add_column("Run")
    table.add_column("Run status")
    table.add_column("Batch job")
    table.add_column("Batch status")
    table.add_column("Reason")
    table.add_column("Backfill")
    for row in rows:
        info = batch_job_status(row["batch_job_id"], region=aws_region)
        backfilled = ""
        if info["status"] == "FAILED" and row["status"] == "started":
            with engine.connection() as conn:
                conn.execute(
                    "update triage.runs set status = 'failed', finished_at = now(),"
                    " error = %(e)s where run_id = %(r)s",
                    {
                        "e": "AWS Batch job failed: "
                        + (info["reason"] or "no statusReason"),
                        "r": row["run_id"],
                    },
                )
            backfilled = "[red]marked failed[/red]"
        table.add_row(
            str(row["run_id"])[:8] + "…",
            row["status"],
            row["batch_job_id"],
            info["status"],
            (info["reason"] or "")[:48],
            backfilled,
        )
    console.print(table)


@postmodel_app.command("crosstabs")
def postmodel_crosstabs(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    parameter: str = typer.Option(
        "100_abs", "--parameter", "-p", help="Top-k cut (e.g. '100_abs', '10_pct')."
    ),
    split_kind: str = typer.Option(
        "test", "--split", help="Prediction split to analyze."
    ),
    top: int = typer.Option(
        15, "--top", "-n", help="Rows to print (all are persisted)."
    ),
    by: Optional[str] = typer.Option(
        None,
        "--by",
        help="abs-error[:CUT]: compare the rows with the largest |forecast − outcome|"
        " (CUT, default 10_pct) with the rest, for a regression model. Persisted as"
        " parameter abs_error_CUT.",
    ),
    against: str = typer.Option(
        "rest",
        "--against",
        help="rest: every row below the cut. near-miss: the next k rows below it (the"
        " near-miss band of triage postmodel near-miss at its default width), for a"
        " classification or regression_ranking model. Persisted as comparison rest or"
        " near_miss.",
    ),
) -> None:
    """Feature means among the top-k vs the rest — what characterizes the list?

    Computes from the model's scored matrix (Parquet, via the storage seam), persists
    long-format rows into ``triage.crosstabs``, prints the most-distinguishing features
    by |log ratio| of means. The dashboard's model card reads the same table. With
    --by abs-error the selected rows are the largest errors, not the top scores. With
    --against near-miss the list is compared with the rows just below the cut.
    """
    from triage.diagnostics import compute_crosstabs

    if against not in ("rest", "near-miss"):
        _plot_fail(f"--against {against!r}: expected rest or near-miss", 2)
    comparison = against.replace("-", "_")
    if by is not None and comparison == "near_miss":
        _plot_fail(
            "--by abs-error selects the largest errors, which have no near-miss band;"
            " --against near-miss compares a top-k cut. Use one or the other.",
            2,
        )
    if comparison == "near_miss":
        _require_type(ctx, "postmodel crosstabs --against near-miss", model_id)
    abs_error_cut: Optional[str] = None
    if by is not None:
        name, _, cut = by.partition(":")
        if name != "abs-error":
            _plot_fail(f"--by {by!r}: expected abs-error or abs-error:CUT", 2)
        abs_error_cut = cut or "10_pct"
        parameter = f"abs_error_{abs_error_cut}"
        _require_type(ctx, "postmodel crosstabs --by abs-error", model_id)
    engine = get_pool(ctx)
    written = compute_crosstabs(
        engine,
        model_id,
        parameter=parameter,
        split_kind=split_kind,
        abs_error_cut=abs_error_cut,
        against=comparison,
    )
    console.print(f"[green]{written} crosstab row(s) persisted.[/green]")
    with engine.connection() as conn:
        rows = conn.execute(
            "select as_of_date, feature, selected_value, rest_value, ratio"
            " from triage.crosstabs"
            " where model_id = %(m)s and parameter = %(p)s and stat = 'mean'"
            "   and comparison = %(c)s and ratio is not null and ratio > 0"
            " order by abs(ln(ratio)) desc limit %(n)s",
            {"m": model_id, "p": parameter, "c": comparison, "n": top},
        ).fetchall()
    versus = "near miss" if comparison == "near_miss" else "rest"
    table = Table(
        title=f"Crosstabs — model {model_id} @ {parameter}, selected vs {versus}"
        " (top |log ratio| of means)",
        box=box.SIMPLE_HEAVY,
    )
    for col in ("As-of", "Feature", "Selected", versus.capitalize(), "Ratio"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            str(r["as_of_date"]),
            r["feature"],
            _fmt(r["selected_value"]),
            _fmt(r["rest_value"]),
            _fmt(r["ratio"], 2),
        )
    console.print(table)


#: The error kinds one persisted leaf can carry (migrations 0027, 0034), as typed.
_LEAF_KINDS = ("fp", "fn", "confusion", "abs-error", "beats-baseline")


def _error_tree_kind(value: str) -> str:
    """``--kind`` of ``postmodel error-tree``: one tree, or the ``both``/``all`` sets.

    ``abs-error`` and ``beats-baseline`` are stored as ``abs_error`` and ``beats_baseline``.
    """
    from triage.diagnostics.error_tree import ERROR_TREE_KINDS

    stored = value.replace("-", "_")
    if stored not in ERROR_TREE_KINDS:
        raise typer.BadParameter(
            f"{value!r} is not an error-tree kind — expected"
            f" {' | '.join(k.replace('_', '-') for k in ERROR_TREE_KINDS)}"
        )
    return stored


def _leaf_kind(value: Optional[str]) -> Optional[str]:
    """``--kind`` of the commands that read persisted leaves: one kind of leaf."""
    if value is not None and value.replace("_", "-") not in _LEAF_KINDS:
        raise typer.BadParameter(
            f"{value!r} is not an error-rule kind — expected {' | '.join(_LEAF_KINDS)}"
        )
    return None if value is None else value.replace("-", "_")


def _error_tree_gate(
    ctx: typer.Context, model_id: int, kind: str, horizon: Optional[float] = None
) -> str:
    """The model's problem type, or exit 2 when the tree kind does not apply to it."""
    from triage import problem_types

    try:
        problem_type = problem_types.model_problem_type(get_pool(ctx), model_id)
    except ValueError as exc:
        _plot_fail(str(exc), 2)
    message = problem_types.error_tree_refusal(model_id, problem_type, kind, horizon)
    if message is not None:
        _plot_fail(message, 2)
    return problem_type


def _recurrence_kind(
    pool: DictRowPool, model_group_id: int, kind: Optional[str], command: str
) -> str:
    """The kind of leaf ``command`` reads for the group, or exit 2 when its problem type
    has no such leaves (``problem_types.recurrence_kind``)."""
    from triage import problem_types

    try:
        return problem_types.recurrence_kind(pool, model_group_id, kind, command)
    except problem_types.WrongProblemType as exc:
        _plot_fail(str(exc), 2)


def _tree_flags(kind: str, parameter: Optional[str]) -> str:
    """The ``error-tree`` flags that fit a kind of leaf at a cut."""
    if kind == "abs_error":
        return "--kind abs-error"
    if kind == "beats_baseline":
        return "--kind beats-baseline"
    return f"-p {parameter} --kind all"


def _leaf_parameter(
    pool: DictRowPool, model_group_id: int, kind: str, parameter: Optional[str]
) -> str:
    """The cut a leaf reader reads: the one given, else the kind's default.

    100_abs for the classification kinds, '' (no cut) for abs_error, and for
    beats_baseline the baseline the group's trees were fitted against most recently.
    """
    if parameter is not None:
        return parameter
    if kind == "abs_error":
        return ""
    if kind != "beats_baseline":
        return "100_abs"
    with pool.connection() as conn:
        row = conn.execute(
            "select ea.parameter from triage.error_analysis ea"
            " join triage.models m on m.model_id = ea.model_id"
            " where m.model_group_id = %(g)s and ea.error_kind = 'beats_baseline'"
            " order by ea.computed_at desc limit 1",
            {"g": model_group_id},
        ).fetchone()
    return "" if row is None else row["parameter"]


def _print_regression_leaves(pool: DictRowPool, model_id: int, kind: str) -> None:
    """The leaves of a regression tree just fitted, as error-tree prints them."""
    from triage.diagnostics import readers

    rows = readers.error_rules(pool, model_id, error_kind=kind, limit=15)
    table = Table(title=f"{kind} leaves — model {model_id}", box=box.SIMPLE_HEAVY)
    if kind == "abs_error":
        for col in ("As-of", "Rule", "n", "Mean |e|", "× MAE", "Bias", "|e| share"):
            table.add_column(col)
        for r in rows:
            s = r["leaf_stats"] or {}
            table.add_row(
                str(r["as_of_date"]),
                r["rule"],
                str(r["n_matched"]),
                _fmt(s.get("mean_abs_error"), 3),
                _fmt(r["error_rate"], 2),
                _fmt(s.get("bias"), 3),
                _fmt_share(s.get("share_of_abs_error")),
            )
        console.print(table)
        return
    for col in ("Rule", "Train n", "Train wins", "Test n", "Test wins", "Gain"):
        table.add_column(col)
    for r in rows:
        s = r["leaf_stats"] or {}
        table.add_row(
            r["rule"],
            str(s.get("train_n")),
            _fmt_share(s.get("train_win_share")),
            str(s.get("test_n")),
            _fmt_share(s.get("test_win_share")),
            _fmt(s.get("total_gain"), 2),
        )
    console.print(table)
    with pool.connection() as conn:
        fit = conn.execute(
            "select parameter, fit_dates, eval_date, auc, base_rate_train,"
            "       base_rate_test from triage.error_tree_fits"
            " where model_id = %(m)s and error_kind = 'beats_baseline'"
            " order by computed_at desc limit 1",
            {"m": model_id},
        ).fetchone()
    if fit is not None:
        console.print(
            f"Fitted on {len(fit['fit_dates'])} date(s) before {fit['eval_date']} against"
            f" {fit['parameter']}: closer on {_fmt_share(fit['base_rate_train'])} of the"
            f" training rows and {_fmt_share(fit['base_rate_test'])} of the test rows;"
            f" AUC on {fit['eval_date']} {_fmt(fit['auc'], 3)}"
        )


@postmodel_app.command("error-tree")
def postmodel_error_tree(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    parameter: str = typer.Option(
        "100_abs", "--parameter", "-p", help="Top-k cut the errors are defined at."
    ),
    kind: str = typer.Option(
        "both",
        "--kind",
        callback=_error_tree_kind,
        help="fp | fn | confusion | both (fp + fn) | all (fp + fn + confusion) for a"
        " classifier; abs-error | beats-baseline for a regression model."
        " regression_ranking reads both families, with positive meaning outcome > 0.",
    ),
    depth: int = typer.Option(3, "--depth", help="Max tree depth (keep it readable)."),
    min_leaf: int = typer.Option(
        30, "--min-leaf", help="Min samples per leaf (rule support floor)."
    ),
    baseline: Optional[int] = typer.Option(
        None,
        "--baseline",
        callback=_optional_natural,
        help="beats-baseline: the baseline model group. Default: the Experiment's"
        " baseline group with the lowest MAE on the rows it shares with the model's.",
    ),
    horizon: Optional[float] = typer.Option(
        None,
        "--horizon",
        callback=_optional_positive,
        help="Survival models (required for them): positive means an observed event at"
        " a duration ≤ H, in the label's duration units; rows censored before H are"
        " dropped. Leaves are stored at -p '<cut>|horizon=<H>'.",
    ),
) -> None:
    """Characterize WHERE the model fails: a shallow tree on the errors → rules.

    fp: within the selected top-k, what marks the wrong flags? fn: among the
    passed-over, what marks the missed positives? confusion: over every labeled row,
    what separates TP, FP, FN and TN (its first splits mostly redraw the cut itself).
    abs-error: over every labeled row, a regression tree on |forecast − outcome|.
    beats-baseline: where is the model closer than its baseline? Fitted on the test
    dates before the model's last and tested on the last; a tie is not closer.
    A survival model reads fp, fn and confusion at --horizon H, which makes its label
    binary.
    Rules persist to ``triage.error_analysis`` with a threshold-free signature (a
    diagnostic — never a score modifier). Linear models also get per-entity β·x
    contributions persisted (``individual_importances``).
    """
    import psycopg

    from triage.diagnostics import compute_error_analysis
    from triage.diagnostics.error_tree import horizon_parameter

    _error_tree_gate(ctx, model_id, kind, horizon)
    engine = get_pool(ctx)
    try:
        written = compute_error_analysis(
            engine,
            model_id,
            parameter=parameter,
            kind=kind,
            max_depth=depth,
            min_samples_leaf=min_leaf,
            baseline_group_id=baseline,
            horizon=horizon,
        )
    except (ValueError, psycopg.errors.RaiseException) as exc:
        _plot_fail(str(exc), 2)
    console.print(f"[green]{written} error rule(s) persisted.[/green]")
    if kind in ("abs_error", "beats_baseline"):
        _print_regression_leaves(engine, model_id, kind)
        return
    if horizon is not None:
        parameter = horizon_parameter(parameter, horizon)
    with engine.connection() as conn:
        rows = conn.execute(
            "select as_of_date, error_kind, rule, n_matched, n_errors, error_rate"
            " from triage.error_analysis"
            " where model_id = %(m)s and parameter = %(p)s"
            " order by error_rate desc, n_matched desc limit 15",
            {"m": model_id, "p": parameter},
        ).fetchall()
    table = Table(
        title=f"Error rules — model {model_id} @ {parameter}", box=box.SIMPLE_HEAVY
    )
    for col in ("As-of", "Kind", "Rule", "n", "Errors", "Rate"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            str(r["as_of_date"]),
            r["error_kind"],
            r["rule"],
            str(r["n_matched"]),
            str(r["n_errors"]),
            _fmt(r["error_rate"], 2),
        )
    console.print(table)


@postmodel_app.command("error-rules")
def postmodel_error_rules(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    suspicious: bool = typer.Option(
        False,
        "--suspicious",
        help="Only the leaves that are suspiciously right: high support and almost no"
        " error (triage.error_rules_suspicious).",
    ),
    max_error: float = typer.Option(
        0.02,
        "--max-error",
        min=0.0,
        max=1.0,
        help="--suspicious: the largest error rate (fp leaves) or non-TP share"
        " (confusion leaves) a leaf may have.",
    ),
    min_support: int = typer.Option(
        30,
        "--min-support",
        min=1,
        help="--suspicious: the fewest rows a leaf may hold.",
    ),
    kind: Optional[str] = typer.Option(
        None,
        "--kind",
        callback=_leaf_kind,
        help="Only one kind of leaf: fp | fn | confusion | abs-error | beats-baseline,"
        " a kind the model's problem type has.",
    ),
    mae_ratio: float = typer.Option(
        0.1,
        "--mae-ratio",
        min=0.0,
        help="--suspicious: the largest mean |e| of an abs-error leaf, as a share of the"
        " date's population MAE.",
    ),
    top: int = typer.Option(15, "--top", "-n", help="Rows to print."),
) -> None:
    """Read the persisted error-tree leaves — no tree is fitted here.

    Without --suspicious: the leaves with the highest error rate first, as the
    dashboard's error-rules panel lists them. With --suspicious: fp leaves with
    error rate ≤ --max-error and confusion leaves whose TP share is ≥ 1 − --max-error,
    each holding ≥ --min-support rows. Lift is the leaf's 1 − error rate over the
    model's precision@ at the same date and cut; a leaf far above the list's own
    precision is worth checking for leakage (a feature that knows the outcome). An
    abs-error leaf is suspicious when its mean |e| is at most --mae-ratio of the date's
    population MAE; its lift is the population MAE over its own.
    """
    from triage import problem_types

    engine = get_pool(ctx)
    if kind is not None:
        # the type first: "nothing persisted" is no answer to a kind it has no leaves of
        try:
            problem_types.require_leaf_kind(
                engine, model_id, kind, "postmodel error-rules"
            )
        except ValueError as exc:  # WrongProblemType, or an unknown model
            _plot_fail(str(exc), 2)
    with engine.connection() as conn:
        persisted = returned_row(
            conn.execute(
                "select count(*) as n from triage.error_analysis where model_id = %(m)s",
                {"m": model_id},
            ).fetchone()
        )["n"]
        if not persisted:
            console.print(
                f"[yellow]no error rules persisted for model {model_id} — run"
                f" `triage postmodel error-tree {model_id} --kind all` first.[/yellow]"
            )
            return
        if suspicious:
            rows = conn.execute(
                "select as_of_date, parameter, error_kind, rule, n_matched,"
                "       error_rate, tp_share, lift, mean_abs_error, population_mae"
                " from triage.error_rules_suspicious(%(m)s, %(e)s, %(s)s, %(r)s)"
                " where %(k)s::text is null or error_kind = %(k)s"
                " limit %(n)s",
                {
                    "m": model_id,
                    "e": max_error,
                    "s": min_support,
                    "r": mae_ratio,
                    "k": kind,
                    "n": top,
                },
            ).fetchall()
        else:
            rows = conn.execute(
                "select as_of_date, parameter, error_kind, rule, n_matched, n_errors,"
                "       error_rate"
                " from triage.error_analysis"
                " where model_id = %(m)s and (%(k)s::text is null or error_kind = %(k)s)"
                " order by error_rate desc, n_matched desc limit %(n)s",
                {"m": model_id, "k": kind, "n": top},
            ).fetchall()
    if suspicious and not rows:
        console.print(
            f"[green]No suspiciously-right leaves for model {model_id} at error"
            f" ≤ {max_error:g} and support ≥ {min_support}.[/green]"
        )
        return
    if suspicious:
        table = Table(
            title=f"Suspiciously right — model {model_id} (error ≤ {max_error:g},"
            f" support ≥ {min_support})",
            box=box.SIMPLE_HEAVY,
        )
        for col in (
            "As-of",
            "Cut",
            "Kind",
            "Rule",
            "n",
            "Rate",
            "TP share",
            "Mean |e|",
            "MAE",
            "Lift",
        ):
            table.add_column(col)
        for r in rows:
            table.add_row(
                str(r["as_of_date"]),
                r["parameter"],
                r["error_kind"],
                r["rule"],
                str(r["n_matched"]),
                _fmt(r["error_rate"], 3),
                _fmt(r["tp_share"], 3),
                _fmt(r["mean_abs_error"], 3),
                _fmt(r["population_mae"], 3),
                _fmt(r["lift"], 2),
            )
    else:
        table = Table(title=f"Error rules — model {model_id}", box=box.SIMPLE_HEAVY)
        for col in ("As-of", "Cut", "Kind", "Rule", "n", "Errors", "Rate"):
            table.add_column(col)
        for r in rows:
            table.add_row(
                str(r["as_of_date"]),
                r["parameter"],
                r["error_kind"],
                r["rule"],
                str(r["n_matched"]),
                str(r["n_errors"]),
                _fmt(r["error_rate"], 2),
            )
    console.print(table)


@postmodel_app.command("error-recurrence")
def postmodel_error_recurrence(
    ctx: typer.Context,
    model_group_id: int = typer.Argument(..., callback=natural_number),
    parameter: Optional[str] = typer.Option(
        None,
        "--parameter",
        "-p",
        help="Top-k cut the error trees were fitted at. Default: 100_abs for the"
        " classification kinds, no cut for abs-error, the latest baseline for"
        " beats-baseline.",
    ),
    kind: Optional[str] = typer.Option(
        None,
        "--kind",
        callback=_leaf_kind,
        help="fp | fn | confusion | abs-error | beats-baseline: a kind the group's"
        " problem type has. Default: its first (fp, or abs-error for a regression"
        " group).",
    ),
    top: int = typer.Option(20, "--top", "-n", help="Rows to print."),
) -> None:
    """On how many of a model group's test dates does each error rule recur?

    Rules are matched by signature — their features and split directions, without
    thresholds — so a rule found on most dates is a stable failure mode, and a
    candidate for a missing feature. Reads triage.error_rule_recurrence; run
    `triage postmodel error-tree` on the group's models first.
    """
    engine = get_pool(ctx)
    kind = _recurrence_kind(engine, model_group_id, kind, "postmodel error-recurrence")
    parameter = _leaf_parameter(engine, model_group_id, kind, parameter)
    with engine.connection() as conn:
        rows = conn.execute(
            "select signature, n_dates, n_dates_total, mean_error_rate, mean_support,"
            "       example_rule"
            " from triage.error_rule_recurrence(%(g)s, %(p)s, %(k)s) limit %(n)s",
            {"g": model_group_id, "p": parameter, "k": kind, "n": top},
        ).fetchall()
    if not rows:
        console.print(
            f"[yellow]no {kind} error rules with a signature for model group"
            f" {model_group_id} at {parameter or 'no cut'} — run `triage postmodel"
            f" error-tree <model_id> {_tree_flags(kind, parameter)}` on its models (rules"
            " written before migration 0027 carry no signature until re-run).[/yellow]"
        )
        return
    table = Table(
        title=f"Rule recurrence — group {model_group_id} @ {parameter or 'no cut'},"
        f" {kind} leaves",
        box=box.SIMPLE_HEAVY,
    )
    for col in ("Signature", "Dates", "Mean rate", "Mean n", "Example rule"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            r["signature"] or "(all)",
            f"{r['n_dates']}/{r['n_dates_total']}",
            _fmt(r["mean_error_rate"], 2),
            _fmt(r["mean_support"], 1),
            r["example_rule"],
        )
    console.print(table)


@postmodel_app.command("compare-rows")
def postmodel_compare_rows(
    ctx: typer.Context,
    experiment_hash: str = typer.Argument(
        ..., help="Experiment hash (a prefix is enough)."
    ),
    groups: Optional[str] = typer.Option(
        None,
        "--groups",
        help="Model groups to compare, comma-separated. Default: every group.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the rows as JSON."),
) -> None:
    """Each model group's error on its own rows and on the rows all of them scored.

    Per test date and group: the labeled rows, those the group scored, those every listed
    group scored, the MAE on the group's own rows, and MAE, RMSE, WAPE and bias on the
    common rows. Reads only; nothing is written.
    """
    import psycopg

    from triage.adapters.common_rows import compared_groups
    from triage.diagnostics import readers

    engine = get_pool(ctx)
    with engine.connection() as conn:
        experiment_hash = _resolve_experiment_hash(conn, experiment_hash)
    ids = _parse_group_ids(groups) if groups is not None else None
    try:
        ids = compared_groups(engine, experiment_hash, ids)
        rows = readers.common_rows(engine, ids)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc
    except psycopg.errors.RaiseException as exc:
        console.print(f"[red]{exc.diag.message_primary}[/red]")
        raise typer.Exit(code=2) from exc
    if as_json:
        console.print_json(json.dumps(rows, default=str))
        return
    if not rows:
        console.print("[yellow]These groups have no scored test date.[/yellow]")
        raise typer.Exit(code=1)
    table = Table(
        title=f"Own rows and common rows — groups {', '.join(map(str, ids))}",
        box=box.SIMPLE_HEAVY,
    )
    for col in (
        "Date",
        "Group",
        "Labeled",
        "Scored",
        "Common",
        "MAE own",
        "MAE common",
        "RMSE common",
        "WAPE common",
        "Bias common",
    ):
        table.add_column(col)
    for r in rows:
        table.add_row(
            str(r["as_of_date"]),
            str(r["model_group_id"]),
            str(r["n_labeled"]),
            str(r["n_scored_own"]),
            str(r["n_common"]),
            _fmt(r["mae_own"]),
            _fmt(r["mae_common"]),
            _fmt(r["rmse_common"]),
            _fmt(r["wape_common"]),
            _fmt(r["bias_common"]),
        )
    console.print(table)


def _cuts(value: Optional[str]) -> Optional[list[str]]:
    """``--sweep 50_abs,100_abs,200_abs``: top-k cuts, comma-separated, each once."""
    if value is None:
        return None
    cuts = [v.strip() for v in value.split(",") if v.strip()]
    malformed = [
        c
        for c in cuts
        if c.count("_") != 1
        or c.split("_")[1] not in ("abs", "pct")
        or not c.split("_")[0].replace(".", "", 1).isdigit()
    ]
    if not cuts or malformed:
        raise typer.BadParameter(
            f"{value!r} — expected comma-separated cuts such as 50_abs,100_abs,10_pct"
        )
    if len(set(cuts)) != len(cuts):
        raise typer.BadParameter(f"{value!r} names a cut more than once")
    return cuts


def _print_overlap_sweep(
    model_a: int, model_b: int, rows: Sequence[Mapping[str, Any]]
) -> None:
    table = Table(
        title=f"List overlap as k grows — m{model_a} vs m{model_b}",
        box=box.SIMPLE_HEAVY,
    )
    for col in ("Cut", "As-of", "k(a)", "k(b)", "∩", "Jaccard"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            r["parameter"],
            str(r["as_of_date"]),
            str(r["k_a"]),
            str(r["k_b"]),
            str(r["n_intersection"]),
            _fmt(r["jaccard"], 3),
        )
    console.print(table)
    corr = {str(r["as_of_date"]): r["rank_corr"] for r in rows}
    console.print(
        "[dim]Rank correlation over the entities both scored (it does not depend on"
        " k): " + "; ".join(f"{d} {_fmt(c, 3)}" for d, c in corr.items()) + "[/dim]"
    )


@postmodel_app.command("compare")
def postmodel_compare(
    ctx: typer.Context,
    model_a: int = typer.Argument(..., callback=natural_number),
    model_b: int = typer.Argument(..., callback=natural_number),
    parameter: Optional[str] = typer.Option(
        None,
        "--parameter",
        "-p",
        help="Top-k cut for the list comparison (default 100_abs).",
    ),
    sweep: Optional[str] = typer.Option(
        None,
        "--sweep",
        callback=_cuts,
        help="Compare the lists at each of these cuts instead of one, e.g."
        " 50_abs,100_abs,200_abs,500_abs: how the agreement changes as k grows.",
    ),
    split_kind: str = typer.Option("test", "--split", help="Prediction split."),
) -> None:
    """Do two models flag the same entities? Top-k overlap + Spearman (migration 0016).

    With --sweep, the Jaccard index at each cut, per shared date (triage plot overlap
    GROUP_A GROUP_B --sweep draws it).
    """
    engine = get_pool(ctx)
    if sweep is not None:
        from triage.diagnostics import readers

        if parameter is not None:
            _plot_fail("Pass --parameter or --sweep, not both.", 2)
        swept = readers.list_overlap_sweep(engine, model_a, model_b, sweep, split_kind)
        if not swept:
            console.print(
                "[yellow]No shared prediction dates — are both models scored on the"
                " same split?[/yellow]"
            )
            return
        _print_overlap_sweep(model_a, model_b, swept)
        return
    parameter = parameter or "100_abs"
    with engine.connection() as conn:
        rows = conn.execute(
            "select as_of_date, k_a, k_b, n_intersection, jaccard, rank_corr"
            " from triage.list_overlap(%(a)s, %(b)s, %(p)s,"
            "        cast(%(s)s as triage.split_kind), null)"
            " order by as_of_date",
            {"a": model_a, "b": model_b, "p": parameter, "s": split_kind},
        ).fetchall()
    if not rows:
        console.print(
            "[yellow]No shared prediction dates — are both models scored on the same"
            " split?[/yellow]"
        )
        return
    table = Table(
        title=f"List overlap — m{model_a} vs m{model_b} @ {parameter}",
        box=box.SIMPLE_HEAVY,
    )
    for col in ("As-of", "k(a)", "k(b)", "∩", "Jaccard", "Rank corr"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            str(r["as_of_date"]),
            str(r["k_a"]),
            str(r["k_b"]),
            str(r["n_intersection"]),
            _fmt(r["jaccard"], 3),
            _fmt(r["rank_corr"], 3),
        )
    console.print(table)


_BAND_NAMES = {"selected": "Selected", "near_miss": "Near miss", "rest": "Rest"}


def _print_near_miss(
    model_id: int, parameter: str, width: str, rows: Sequence[Mapping[str, Any]]
) -> None:
    by_date: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        by_date.setdefault(str(r["as_of_date"]), []).append(r)
    for day, bands in by_date.items():
        table = Table(
            title=f"Near miss — model {model_id} at {day}, top {parameter}, band {width}",
            box=box.SIMPLE_HEAVY,
        )
        for col in (
            "Band",
            "Ranks",
            "Rows",
            "Labeled",
            "Positive",
            "Base rate",
            "Mean outcome",
            "Mean score",
        ):
            table.add_column(col)
        for r in bands:
            ranks = (
                "—"
                if r["first_rank"] is None
                else f"{r['first_rank']}–{r['last_rank']}"
            )
            table.add_row(
                _BAND_NAMES[r["band"]],
                ranks,
                str(r["n"]),
                str(r["n_labeled"]),
                str(r["n_positive"]),
                _fmt_share(r["base_rate"]),
                _fmt(r["mean_outcome"]),
                _fmt(r["mean_score"]),
            )
        console.print(table)


@postmodel_app.command("near-miss")
def postmodel_near_miss(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    parameter: str = typer.Option(
        "100_abs", "--parameter", "-p", help="Top-k cut (e.g. '100_abs', '10_pct')."
    ),
    width: Optional[str] = typer.Option(
        None,
        "--width",
        help="The near-miss band's size, as a cut (default: the cut itself, so the band"
        " holds the next k rows).",
    ),
    split_kind: str = typer.Option("test", "--split", help="Prediction split."),
    as_of_date: Optional[str] = typer.Option(
        None,
        "--date",
        callback=_plot_date,
        help="One scored date, YYYY-MM-DD (default: every one).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the rows as JSON."),
) -> None:
    """Do the rows just below the cut differ from the rows inside it?

    Three bands of the population ranking on each scored date: the selected top k, the
    near miss (the next w rows) and the rest. Each shows its rows, its labeled rows, the
    base rate and mean outcome of the labeled ones and the mean score of all of them. A
    near-miss base rate close to the selected one says the cut falls inside a block of
    similar rows; triage postmodel crosstabs MODEL --against near-miss shows how their
    features differ. Read from triage.near_miss, nothing persisted. Classification and
    regression_ranking models (positive means outcome > 0).
    """
    import psycopg

    from triage.diagnostics import readers

    _require_type(ctx, "postmodel near-miss", model_id)
    pool = get_pool(ctx)
    try:
        rows = readers.near_miss(
            pool, model_id, parameter, width, split_kind, as_of_date
        )
    except psycopg.errors.RaiseException as exc:  # a malformed cut
        _plot_fail(exc.diag.message_primary or str(exc), 2)
    if not rows:
        _plot_fail(
            f"Model {model_id} has no scored {split_kind} row"
            + (f" at {as_of_date}" if as_of_date else "")
            + " — score it first: triage run <config>.",
            1,
        )
    if as_json:
        console.print_json(json.dumps(rows, default=str))
        return
    _print_near_miss(model_id, parameter, width or parameter, rows)


def _print_prototypes(
    model_id: int, parameter: str, rows: Sequence[Mapping[str, Any]], shown: int
) -> None:
    by_date: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        by_date.setdefault(str(r["as_of_date"]), []).append(r)
    for day, protos in by_date.items():
        table = Table(
            title=f"Prototypes — model {model_id} at {day}, top {parameter}",
            box=box.SIMPLE_HEAVY,
        )
        for col in (
            "Class",
            "Rows",
            "Rank",
            "Entity",
            "Distance",
            "Largest deviations",
        ):
            table.add_column(col)
        for r in protos:
            devs = ", ".join(
                f"{d['feature']} {d['deviation']:+.2f}σ"
                for d in r["deviations"][:shown]
            )
            table.add_row(
                r["class"].upper(),
                str(r["class_size"]),
                str(r["rank"]),
                str(r["entity_id"]),
                _fmt(r["distance"], 3),
                devs or "—",
            )
        console.print(table)


@postmodel_app.command("prototypes")
def postmodel_prototypes(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    parameter: str = typer.Option(
        "100_abs", "--parameter", "-p", help="Top-k cut (e.g. '100_abs', '10_pct')."
    ),
    n: int = typer.Option(
        3, "-n", "--n", callback=natural_number, help="Prototypes per class."
    ),
    split_kind: str = typer.Option("test", "--split", help="Prediction split."),
    as_of_date: Optional[str] = typer.Option(
        None,
        "--date",
        callback=_plot_date,
        help="One scored date, YYYY-MM-DD (default: every one).",
    ),
    deviations: int = typer.Option(
        3,
        "--deviations",
        callback=natural_number,
        help="Deviations printed per prototype (10 are persisted).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the rows as JSON."),
) -> None:
    """The most typical entities of each class at the cut: compute, persist, print.

    On each scored date the labeled rows split into TP, FP, FN and TN at the top-k cut
    (positive means outcome > 0). The features are z-scored over the date's labeled
    rows, and each class keeps the -n entities nearest its centroid (Euclidean), with
    their largest deviations from it in standard deviations. Descriptive: nothing is
    fitted. Rows persist to triage.prototypes. Classification and regression_ranking
    models.
    """
    import psycopg

    from triage.diagnostics import readers
    from triage.diagnostics.prototypes import compute_prototypes

    _require_type(ctx, "postmodel prototypes", model_id)
    pool = get_pool(ctx)
    try:
        computed = compute_prototypes(
            pool, model_id, parameter, n, split_kind, as_of_date
        )
    except (ValueError, OSError) as exc:
        _plot_fail(str(exc), 2)
    except psycopg.errors.RaiseException as exc:  # a malformed cut
        _plot_fail(exc.diag.message_primary or str(exc), 2)
    if not computed.dates:
        _plot_fail(
            f"Model {model_id} has no labeled {split_kind} row in its scored matrix"
            + (f" at {as_of_date}" if as_of_date else "")
            + " — score and label it first: triage run <config>.",
            1,
        )
    rows = [
        r
        for d in computed.dates
        for r in readers.prototypes(pool, model_id, parameter, d, split_kind)
    ]
    if as_json:
        console.print_json(json.dumps(rows, default=str))
        return
    console.print(f"[green]{computed.rows_written} prototype row(s) persisted.[/green]")
    for d, dropped in computed.dropped_features.items():
        console.print(
            f"[dim]{d}: {len(dropped)} feature(s) constant over the labeled rows, left"
            " out of the distance.[/dim]"
        )
    _print_prototypes(model_id, parameter, rows, deviations)


def _require_type(ctx: typer.Context, command: str, model_id: int) -> str:
    """The model's problem type, or exit 2 when ``command`` does not read it."""
    from triage import problem_types

    try:
        return problem_types.require(get_pool(ctx), command, model_id)
    except ValueError as exc:  # WrongProblemType, or an unknown model
        _plot_fail(str(exc), 2)


def _residual_cut(value: str) -> str:
    """``--by`` of ``postmodel residuals``: date, a history segment or ``subset:NAME``."""
    from triage.diagnostics.readers import RESIDUAL_CUTS

    if (
        value == "date"
        or value in RESIDUAL_CUTS
        or (value.startswith("subset:") and len(value) > len("subset:"))
    ):
        return value
    raise typer.BadParameter(
        f"{value!r} is not a cut — expected date | {' | '.join(RESIDUAL_CUTS)}"
        " | subset:NAME"
    )


def _forecast_structure(row: Mapping[str, Any]) -> str:
    """One line: how many distinct forecasts, the most frequent one, the range."""
    return (
        f"{row['n_distinct_scores']} distinct values; {row['mode_share']:.0%} of rows at"
        f" {row['mode_score']:.4g}; minimum {row['min_score']:.4g}, maximum"
        f" {row['max_score']:.4g}; {row['negative_share']:.1%} negative"
    )


def _print_residual_dates(
    rows: Sequence[Mapping[str, Any]], quantile: Optional[float]
) -> None:
    table = Table(title="Errors per test date", box=box.SIMPLE_HEAVY)
    columns = ["Date", "n", "Σy", "MAE", "RMSE", "WAPE", "Bias", "Top 100", "Top 1%"]
    columns.append("y ≤ ŷ")
    if quantile is not None:
        columns.append(f"y ≤ ŷ − τ ({quantile:g})")
    for col in columns:
        table.add_column(col)
    for r in rows:
        cells = [
            str(r["as_of_date"]),
            str(r["n"]),
            _fmt(r["sum_outcome"], 1),
            _fmt(r["mae"]),
            _fmt(r["rmse"]),
            _fmt(r["wape"]),
            _fmt(r["bias"]),
            _fmt_share(r["top100_error_share"]),
            _fmt_share(r["top1pct_error_share"]),
            _fmt_share(r["coverage_point"]),
        ]
        if quantile is not None:
            cells.append(_fmt(r["coverage_point"] - quantile, 3))
        table.add_row(*cells)
    console.print(table)


def _print_residual_segments(cut: str, rows: Sequence[Mapping[str, Any]]) -> None:
    table = Table(title=f"Errors by {cut}, pooled over the dates", box=box.SIMPLE_HEAVY)
    for col in (
        "Segment",
        "Rows",
        "Entities",
        "Σy",
        "MAE",
        "WAPE",
        "Bias",
        "|e| share",
    ):
        table.add_column(col)
    for r in rows:
        table.add_row(
            r["segment"],
            str(r["n"]),
            str(r["entities"]),
            _fmt(r["sum_outcome"], 1),
            _fmt(r["mae"]),
            _fmt(r["wape"]),
            _fmt(r["bias"]),
            _fmt_share(r["share_of_abs_error"]),
        )
    console.print(table)


def _print_largest_errors(rows: Sequence[Mapping[str, Any]]) -> None:
    table = Table(title="Largest errors", box=box.SIMPLE_HEAVY)
    for col in ("Entity", "Label", "Date", "Forecast", "Outcome", "Error"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            str(r["entity_id"]),
            r["label"] or "—",
            str(r["as_of_date"]),
            _fmt(r["forecast"], 2),
            _fmt(r["outcome"], 2),
            _fmt(r["error"], 2),
        )
    console.print(table)


@postmodel_app.command("residuals")
def postmodel_residuals(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    by: Optional[str] = typer.Option(
        None,
        "--by",
        callback=lambda v: None if v is None else _residual_cut(v),
        help="One table only: date | band | sbc | cold-start | subset:NAME. Default:"
        " the date summary, the band table, cold start against the rest, the forecast"
        " structure and the largest errors.",
    ),
    top: int = typer.Option(
        20, "--top", "-n", callback=natural_number, help="Largest errors to list."
    ),
    quantiles: bool = typer.Option(
        False,
        "--quantiles",
        help="Add the gap between point coverage (share of y ≤ ŷ) and the quantile τ"
        " the model declares.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the rows as JSON."),
) -> None:
    """Where a regression model's errors are: by date, history segment and entity.

    Segments come from each entity's labels before the date, on the label-date grid the
    target-history lags use: ``band`` cuts the mean prior label at 0, 10, 100 and 1,000,
    ``sbc`` is its Syntetos–Boylan class, and ``cold-start`` sets the entities with no
    prior label apart. Bias is the mean of forecast − outcome. Reads only; nothing is
    written. Regression and regression_ranking models only.
    """
    import psycopg

    from triage.diagnostics import readers

    _require_type(ctx, "postmodel residuals", model_id)
    pool = get_pool(ctx)
    quantile: Optional[float] = None
    if quantiles:
        with pool.connection() as conn:
            quantile = returned_row(
                conn.execute(
                    "select forecast_quantile from triage.models where model_id = %(m)s",
                    {"m": model_id},
                ).fetchone()
            )["forecast_quantile"]
    cuts = (
        [by]
        if by not in (None, "date")
        else ([] if by == "date" else ["band", "cold-start"])
    )
    try:
        dates = readers.residual_summary(pool, model_id) if by in (None, "date") else []
        segments = {
            cut: readers.residuals_by_segment(pool, model_id, cut, pooled=True)
            for cut in cuts
        }
        largest = readers.largest_errors(pool, model_id, top) if by is None else []
    except ValueError as exc:  # an unknown or ambiguous Subset
        _plot_fail(str(exc), 2)
    except psycopg.errors.RaiseException as exc:
        _plot_fail(exc.diag.message_primary or str(exc), 2)
    if as_json:
        payload: dict[str, Any] = {"model_id": model_id, "forecast_quantile": quantile}
        if by in (None, "date"):
            payload["dates"] = dates
        payload["segments"] = segments
        if by is None:
            payload["largest_errors"] = largest
        console.print_json(json.dumps(payload, default=str))
        return
    if not dates and not any(segments.values()):
        console.print(
            f"[yellow]Model {model_id} has no labeled test rows — score and evaluate it"
            " first: triage run <config>.[/yellow]"
        )
        raise typer.Exit(code=1)
    if dates:
        _print_residual_dates(dates, quantile)
        if quantiles and quantile is None:
            console.print(
                f"[dim]Model {model_id} declares no forecast quantile: the y ≤ ŷ column"
                " is its point coverage only.[/dim]"
            )
    for cut, rows in segments.items():
        _print_residual_segments(cut, rows)
    if by is None and dates:
        latest = dates[-1]
        console.print(
            f"Forecast structure on {latest['as_of_date']}: {_forecast_structure(latest)}"
        )
    if largest:
        _print_largest_errors(largest)


def _print_baseline_segments(rows: Sequence[Mapping[str, Any]]) -> None:
    table = Table(title="Model against baseline, per segment", box=box.SIMPLE_HEAVY)
    for col in (
        "Cut",
        "Segment",
        "Rows",
        "Σy",
        "MAE model",
        "MAE base",
        "WAPE model",
        "WAPE base",
        "Bias model",
        "Closer",
        "Wins",
        "Excess |e|",
        "Excess share",
    ):
        table.add_column(col)
    for r in rows:
        table.add_row(
            r["cut"],
            r["segment"],
            str(r["n"]),
            _fmt(r["sum_outcome"], 1),
            _fmt(r["mae_m"]),
            _fmt(r["mae_b"]),
            _fmt(r["wape_m"]),
            _fmt(r["wape_b"]),
            _fmt(r["bias_m"]),
            _fmt_share(r["closer_share"]),
            "yes" if r["model_wins"] else "no",
            _fmt(r["excess_abs_error"], 1),
            _fmt_share(r["excess_share"]),
        )
    console.print(table)


def _print_entity_wins(title: str, e: Mapping[str, Any]) -> None:
    console.print(
        f"{title}: {e['n']} — model wins {_fmt_share(e['won_share'])}, ties"
        f" {_fmt_share(e['tie_share'])}; the won ones hold"
        f" {_fmt_share(e['outcome_share_won'])} of Σy; median error ratio"
        f" (model / baseline) {_fmt(e['median_error_ratio'], 3)}"
    )


@postmodel_app.command("baseline")
def postmodel_baseline(
    ctx: typer.Context,
    model_group_id: int = typer.Argument(..., callback=natural_number),
    baseline: Optional[int] = typer.Option(
        None,
        "--baseline",
        callback=_optional_natural,
        help="The baseline model group. Default: the Experiment's baseline group with"
        " the lowest MAE on the rows it shares with MODEL_GROUP.",
    ),
    cut: str = typer.Option(
        "all",
        "--cut",
        help="band | sbc | cold-start | subset:NAME | all (every cut and Subset).",
    ),
    entity_group_query: Optional[pathlib.Path] = typer.Option(
        None,
        "--entity-group-query",
        exists=True,
        dir_okay=False,
        help="SQL file returning entity_id, group_key: repeats the entity table at that"
        " coarser level.",
    ),
    experiment: Optional[str] = typer.Option(
        None,
        "--experiment",
        help="The Experiment (a hash prefix), when the group has models in several.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the result as JSON."),
) -> None:
    """Where a regression model group beats its baseline, on the rows both scored.

    Per segment (target-history band, Syntetos–Boylan class, cold start, each Subset):
    both groups' MAE, WAPE and bias, and the model's excess error. Per entity, pooled
    over the dates: the share won. Then whether wins concentrate on the same entities
    beyond chance (Poisson-binomial counts and a chi-square test), and how the entities
    won on the earlier dates fare on the last one. Ties are not wins. Reads only.

    Exit 1 when the groups share fewer than two test dates: the chance and out-of-time
    tables need two.
    """
    from triage.diagnostics.baseline_compare import (
        ComparisonError,
        compare_to_baseline,
        entity_groups_from_query,
    )

    pool = get_pool(ctx)
    try:
        groups = (
            entity_groups_from_query(pool, entity_group_query.read_text())
            if entity_group_query is not None
            else None
        )
        result = compare_to_baseline(
            pool,
            model_group_id,
            baseline,
            experiment_hash=experiment,
            cut=cut,
            entity_groups=groups,
        )
    except ComparisonError as exc:
        _plot_fail(str(exc), 2)
    if as_json:
        console.print_json(json.dumps(result.to_dict(), default=str))
        raise typer.Exit(code=0 if len(result.dates) >= 2 else 1)
    chosen = " (chosen: lowest MAE on shared rows)" if result.baseline_chosen else ""
    console.print(
        f"Group {result.model_group_id} against baseline group"
        f" {result.baseline_group_id}{chosen}: {result.n_rows} shared rows on"
        f" {len(result.dates)} test date(s)."
    )
    _print_baseline_segments(result.segments)
    if result.segment_win_share is not None:
        console.print(f"Segments won: {_fmt_share(result.segment_win_share)}")
    _print_entity_wins("Entities", result.entities)
    if result.entity_groups is not None:
        _print_entity_wins("Entity groups", result.entity_groups)
        if result.entity_groups["n_unmapped_rows"]:
            console.print(
                f"[dim]{result.entity_groups['n_unmapped_rows']} rows have an entity the"
                " query maps to no group; they are left out of that table.[/dim]"
            )
    if result.chance is None or result.out_of_time is None:
        console.print(
            "[yellow]The groups share fewer than two test dates (or no entity is on all"
            " of them): the chance and out-of-time tables are skipped.[/yellow]"
        )
        raise typer.Exit(code=1)
    c = result.chance
    table = Table(
        title=f"Dates won per entity — {c['n_entities']} entities on all"
        f" {c['n_dates']} dates",
        box=box.SIMPLE_HEAVY,
    )
    for col in ("Dates won", "Observed", "Expected by chance"):
        table.add_column(col)
    for cell in c["cells"]:
        table.add_row(
            cell["wins"], f"{cell['observed']:.0f}", f"{cell['expected']:.1f}"
        )
    console.print(table)
    if c["p_value"] is None:
        console.print("[dim]One cell after merging: no chi-square test.[/dim]")
    else:
        console.print(
            f"chi-square {c['chi_square']:.2f} on {c['dof']} df, p = {c['p_value']:.3g}"
        )
    console.print(
        f"P(win last date) {_fmt_share(c['p_win_last'])}; P(win last | won all"
        f" {c['n_dates'] - 1} earlier) {_fmt_share(c['p_win_last_given_all_earlier'])}"
        f" over {c['n_won_all_earlier']} entities"
    )
    o = result.out_of_time
    console.print(
        f"Out of time: the {o['n_leaders']} entities the model won before"
        f" {o['last_date']}, on that date — MAE model {_fmt(o['mae_m'])}, baseline"
        f" {_fmt(o['mae_b'])} ({o['n_rows']} rows)"
    )


@postmodel_app.command("structure")
def postmodel_structure(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    min_rows: int = typer.Option(
        2,
        "--min-rows",
        callback=natural_number,
        help="Report the tree leaves fitted on fewer training rows than this.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the result as JSON."),
) -> None:
    """Checks on the fitted model: its forecast's shape, its leaves or its coefficients.

    For a regression model, the forecast structure of the latest test date (distinct
    values, the most frequent one, the range, the negative share). For a tree or tree
    ensemble, the leaves fitted on fewer than --min-rows training rows and their values.
    For a linear forecast, the change of the mean forecast from train to test split by
    feature family, β·(x̄ test − x̄ train), checked against the stored predictions.

    Exit 1 when the estimator is neither a supported tree nor linear (HistGradientBoosting
    and LightGBM included): its leaves are not read.
    """
    from triage.diagnostics.structure import model_structure

    try:
        payload = model_structure(get_pool(ctx), model_id, min_rows)
    except (ValueError, OSError) as exc:
        _plot_fail(str(exc), 2)
    unavailable: list[str] = payload["unavailable"]
    found = "leaf_support" in payload or "mean_shift" in payload
    if as_json:
        payload.pop("problem_type")  # the dashboard route reads it; --json never had it
        console.print_json(json.dumps(payload, default=str))
        raise typer.Exit(code=0 if found else 1)
    console.print(
        f"Model {model_id}: {payload['estimator']} ({payload['problem_type']})"
    )
    structure = payload.get("forecast_structure")
    if structure:
        console.print(
            f"Forecast structure on {structure['as_of_date']}:"
            f" {_forecast_structure(structure)}"
        )
    support = payload.get("leaf_support")
    if support:
        per = support["leaves_per_tree"]
        console.print(
            f"{support['n_trees']} tree(s), {per['min']}–{per['max']} leaves each (mean"
            f" {per['mean']:.1f}); {support['small_leaves']} leaves fitted on fewer than"
            f" {min_rows} training rows, in {support['trees_with_small_leaf']} tree(s)"
        )
        if support["small"]:
            table = Table(title="Leaves on few training rows", box=box.SIMPLE_HEAVY)
            for col in ("Tree", "Node", "Rows", "Value"):
                table.add_column(col)
            for r in support["small"]:
                table.add_row(
                    str(r["tree"]), str(r["node"]), str(r["n_rows"]), _fmt(r["value"])
                )
            console.print(table)
    shift = payload.get("mean_shift")
    if shift:
        console.print(
            f"Mean forecast {_fmt(shift['mean_forecast_train'])} on the train matrix,"
            f" {_fmt(shift['mean_forecast_test'])} on the test matrix (stored"
            f" {_fmt(shift['stored_mean_test'])}, gap {_fmt(shift['check_error'], 8)}):"
            f" a shift of {_fmt(shift['shift'])}"
        )
        table = Table(title="Mean shift by feature family", box=box.SIMPLE_HEAVY)
        for col in ("Family", "Features", "β·Δx̄", "|share|"):
            table.add_column(col)
        for r in shift["families"][:10]:
            table.add_row(
                r["family"],
                str(r["n_features"]),
                _fmt(r["contribution"]),
                _fmt_share(r["share"]),
            )
        console.print(table)
        table = Table(title="Largest feature contributions", box=box.SIMPLE_HEAVY)
        for col in ("Feature", "β", "x̄ train", "x̄ test", "β·Δx̄"):
            table.add_column(col)
        for r in shift["features"][:10]:
            table.add_row(
                r["feature"],
                _fmt(r["beta"]),
                _fmt(r["mean_train"]),
                _fmt(r["mean_test"]),
                _fmt(r["contribution"]),
            )
        console.print(table)
    if not found:
        for message in unavailable:
            console.print(f"[yellow]{message}[/yellow]")
        raise typer.Exit(code=1)


@postmodel_app.command("importance")
def postmodel_importance(
    ctx: typer.Context,
    model_group_id: int = typer.Argument(..., callback=natural_number),
    top: int = typer.Option(
        5,
        "--top",
        callback=natural_number,
        help="Features compared between train ends.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the result as JSON."),
) -> None:
    """Each feature family's share of a model group's importance, and its stability.

    A family is the source column a feature is built from: every aggregation and interval
    of inspections.date is one family. Per model, in training order, the share of
    Σ|importance| each family holds; then the Jaccard index of the --top features between
    consecutive train ends. Reads triage.feature_importances.
    """
    from triage.diagnostics.structure import importance_by_family

    result = importance_by_family(get_pool(ctx), model_group_id, top)
    if as_json:
        console.print_json(json.dumps(result, default=str))
        return
    if not result["models"]:
        console.print(
            f"[yellow]Model group {model_group_id} has no feature importances — its"
            " estimators expose none, or it was never trained.[/yellow]"
        )
        raise typer.Exit(code=1)
    families: list[str] = []
    for m in result["models"]:
        for fam in m["families"]:
            if fam not in families:
                families.append(fam)
    shown = families[:8]
    table = Table(
        title=f"Importance share by family — group {model_group_id}",
        box=box.SIMPLE_HEAVY,
    )
    for col in ("Model", "Train end", *shown):
        table.add_column(col)
    for m in result["models"]:
        table.add_row(
            str(m["model_id"]),
            str(m["train_end_time"]),
            *[_fmt_share(m["families"].get(f)) for f in shown],
        )
    console.print(table)
    for s in result["stability"]:
        console.print(
            f"top-{top} Jaccard, model {s['previous_model_id']} → {s['model_id']}:"
            f" {_fmt(s['jaccard'], 2)}"
        )


@postmodel_app.command("sensitivity")
def postmodel_sensitivity(
    ctx: typer.Context,
    experiment_hash: str = typer.Argument(
        ..., help="Experiment hash (a prefix is enough)."
    ),
    param: str = typer.Option(..., "--param", help="The hyperparameter, e.g. alpha."),
    metric: str = typer.Option(
        "mae", "--metric", help="The metric averaged over dates."
    ),
    parameter: str = typer.Option(
        "", "--parameter", "-p", help="The metric parameter."
    ),
    model_type: Optional[str] = typer.Option(
        None, "--model-type", help="The class, when several set --param."
    ),
    common_rows: bool = typer.Option(
        False,
        "--common-rows",
        help="Evaluate the groups on the rows all of them scored first.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the result as JSON."),
) -> None:
    """The metric for each value of one hyperparameter, other hyperparameters fixed.

    Compares the model groups of one class in the Experiment whose hyperparameters differ
    only in --param; refuses groups that differ in another one as well.
    """
    from triage.diagnostics.structure import sensitivity

    pool = get_pool(ctx)
    with pool.connection() as conn:
        experiment_hash = _resolve_experiment_hash(conn, experiment_hash)
    try:
        result = sensitivity(
            pool,
            experiment_hash,
            param,
            metric=metric,
            parameter=parameter,
            model_type=model_type,
            common_rows=common_rows,
        )
    except ValueError as exc:
        _plot_fail(str(exc), 2)
    if as_json:
        console.print_json(json.dumps(result, default=str))
        return
    rows_note = " on common rows" if common_rows else ""
    table = Table(
        title=f"{result['model_type']}: {metric}{rows_note} by {param}",
        box=box.SIMPLE_HEAVY,
    )
    for col in (param, "Group", f"Mean {metric}", "Dates"):
        table.add_column(col)
    for r in result["rows"]:
        table.add_row(
            str(r["value"]), str(r["model_group_id"]), _fmt(r["mean_metric"]),
            str(r["n_dates"]),
        )  # fmt: skip
    console.print(table)


def _undefined_note(kind: str, rows: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """Why every value of one survival kind is undefined, or None when one is defined."""
    if not rows or any(r["value"] is not None for r in rows):
        return None
    reasons = sorted({r["extra"].get("undefined") or "no value" for r in rows})
    return f"{kind}: {'; '.join(reasons)}"


def _print_survival(model_id: int, estimator: str, result: Mapping[str, Any]) -> None:
    """One date of ``postmodel survival``, as persisted."""
    kinds = result["kinds"]
    h = float(result["horizon"])
    pop = next(r for r in kinds["km_decile"] if r["bin"] == 0)
    console.print(
        f"Model {model_id} ({estimator}) on {result['as_of_date']}, horizon {h:g}:"
        f" {pop['n']} labeled rows, {pop['extra']['n_events']} events by the horizon,"
        f" KM probability of the event {_fmt_share(pop['value'])}"
    )
    table = Table(title=f"Risk deciles at horizon {h:g}", box=box.SIMPLE_HEAVY)
    for col in ("Decile", "Rows", f"Events ≤ {h:g}", "KM P(event)", "Lift", "Score"):
        table.add_column(col)
    for r in kinds["km_decile"]:
        if r["bin"] == 0:
            continue
        table.add_row(
            str(r["bin"]), str(r["n"]), str(r["extra"]["n_events"]),
            _fmt_share(r["value"]), _fmt(r["extra"].get("lift"), 2),
            _fmt(r["extra"].get("mean_score"), 3),
        )  # fmt: skip
    console.print(table)
    logrank = kinds["logrank"][0] if kinds["logrank"] else None
    uno = kinds["uno_c"][0] if kinds["uno_c"] else None
    if logrank is not None and logrank["value"] is not None:
        console.print(
            f"Log-rank across the risk tertiles: p = {logrank['value']:.3g}"
            f" (chi² {_fmt(logrank['extra'].get('chisq'), 2)})"
        )
    if uno is not None and uno["value"] is not None:
        console.print(
            f"Uno's C up to the horizon: {uno['value']:.4f}"
            f" ({uno['extra'].get('n_before')} rows before {h:g})"
        )
    by_t: dict[float, dict[str, Any]] = {}
    for kind in ("auc_t", "brier"):
        for r in kinds[kind]:
            by_t.setdefault(r["t"], {})[kind] = r
    if any(r["value"] is not None for k in ("auc_t", "brier") for r in kinds[k]):
        table = Table(title="Over time", box=box.SIMPLE_HEAVY)
        for col in ("t", "AUC(t)", "Brier(t)", "Brier, training KM"):
            table.add_column(col)
        for t_, row in sorted(by_t.items()):
            auc, brier = row.get("auc_t"), row.get("brier")
            table.add_row(
                f"{t_:g}",
                _fmt(None if auc is None else auc["value"], 3),
                _fmt(None if brier is None else brier["value"], 3),
                _fmt(None if brier is None else brier["extra"].get("km_reference"), 3),
            )
        console.print(table)
    deciles = [r for r in kinds["calibration"] if r["bin"] > 0]
    if deciles:
        table = Table(
            title=f"Calibration at horizon {h:g}, per decile of predicted S({h:g})",
            box=box.SIMPLE_HEAVY,
        )
        for col in ("Decile", "Rows", "Predicted S", "KM S", "|gap|"):
            table.add_column(col)
        for r in deciles:
            table.add_row(
                str(r["bin"]), str(r["n"]), _fmt(r["extra"].get("predicted"), 3),
                _fmt(r["value"], 3), _fmt(r["extra"].get("gap"), 3),
            )  # fmt: skip
        console.print(table)
        summary = next(r for r in kinds["calibration"] if r["bin"] == 0)["extra"]
        console.print(
            f"ICI {_fmt(summary.get('ici'), 4)}, E50 {_fmt(summary.get('e50'), 4)}"
            f" over {summary.get('n_deciles')} decile(s)"
        )
    for kind in ("km_decile", "logrank", "uno_c", "auc_t", "brier", "calibration"):
        note = _undefined_note(kind, kinds[kind])
        if note is not None:
            # markup off: a reason may hold an interval in brackets
            console.print(note, style="yellow", markup=False, highlight=False)


@postmodel_app.command("survival")
def postmodel_survival(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    horizon: float = typer.Option(
        ...,
        "--horizon",
        callback=_optional_positive,
        help="The time the deciles, Uno's C and calibration are read at, in the units"
        " of the label's duration.",
    ),
    times: Optional[str] = typer.Option(
        None,
        "--times",
        help="The AUC(t) and Brier(t) grid, comma-separated (e.g. 7,14,30,60). Default:"
        " ten evenly spaced times up to the horizon.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the rows as JSON."),
) -> None:
    """A survival model's censoring-aware diagnostics: compute, persist and print them.

    Risk deciles with the Kaplan-Meier probability of the event by the horizon and its
    lift; KM curves by risk tertile with a log-rank test; Uno's C up to the horizon and
    AUC(t) over the grid; and, for an estimator with predict_survival_function, Brier(t)
    over the grid and calibration at the horizon (ICI, E50). The censoring distribution is
    read from the train matrix's labels. Rows persist to triage.survival_diagnostics, for
    triage plot km, brier and survival-calibration. Survival models only.
    """
    import psycopg

    from triage.diagnostics import readers
    from triage.diagnostics.survival import compute_survival_diagnostics

    grid = _positive_times(times)
    _require_type(ctx, "postmodel survival", model_id)
    pool = get_pool(ctx)
    try:
        computed = compute_survival_diagnostics(pool, model_id, horizon, grid)
    except (ValueError, OSError) as exc:
        _plot_fail(str(exc), 2)
    except psycopg.errors.RaiseException as exc:
        _plot_fail(exc.diag.message_primary or str(exc), 2)
    if not computed.dates:
        _plot_fail(
            f"Model {model_id} has no scored test row with a survival label — score and"
            " evaluate it first: triage run <config>.",
            1,
        )
    results = [
        readers.survival_diagnostics(pool, model_id, computed.horizon, d)
        for d in computed.dates
    ]
    if as_json:
        payload = {
            "model_id": model_id,
            "estimator": computed.estimator,
            "horizon": computed.horizon,
            "times": computed.times,
            "dates": results,
        }
        console.print_json(json.dumps(payload, default=str))
        return
    console.print(
        f"[green]{computed.rows_written} survival diagnostic row(s) persisted.[/green]"
    )
    for result in results:
        if result is not None:
            _print_survival(model_id, computed.estimator, result)


@postmodel_app.command("kinds", hidden=True)
def postmodel_kinds(
    as_json: bool = typer.Option(False, "--json", help="Print the table as JSON."),
) -> None:
    """Which postmodel and plot commands read which problem types, for a front end.

    The table the commands' own gates read (triage.problem_types): each gated command
    with the problem types it reads and what to run instead for the others, then the
    error-tree kinds and the --horizon rule of each type, then the kinds of leaf the
    recurrence commands read per type. A command not listed reads every type. triage.el
    reads it once a session to grey out what would exit 2. Needs no database.
    """
    from triage import problem_types
    from triage.overview import CONTRACT

    table = problem_types.kinds_table()
    if as_json:
        console.print_json(json.dumps({"contract": CONTRACT, **table}))
        return
    commands = Table(title="Commands gated by problem type", box=box.SIMPLE_HEAVY)
    for col in ("Command", "Reads", "Instead"):
        commands.add_column(col)
    for name, entry in table["commands"].items():
        commands.add_row(
            f"triage {name}",
            ", ".join(entry["accepts"]),
            "; ".join(f"{t}: {cmd}" for t, cmd in entry["instead"].items()),
        )
    console.print(commands)
    trees = Table(title="triage postmodel error-tree", box=box.SIMPLE_HEAVY)
    for col in ("Problem type", "--kind", "--horizon"):
        trees.add_column(col)
    for problem_type, rule in table["error_tree"].items():
        trees.add_row(problem_type, ", ".join(rule["kinds"]), rule["horizon"])
    console.print(trees)
    recurrence = Table(
        title="triage postmodel error-recurrence, triage plot recurrence",
        box=box.SIMPLE_HEAVY,
    )
    for col in ("Problem type", "--kind"):
        recurrence.add_column(col)
    for problem_type, rule in table["error_recurrence"].items():
        recurrence.add_row(problem_type, ", ".join(rule["kinds"]))
    console.print(recurrence)


@app.command("archive")
def archive_command(
    ctx: typer.Context,
    experiment_hash: str = typer.Argument(
        ..., help="Experiment to archive (removes it from the GC root set)."
    ),
) -> None:
    """Soft-archive an experiment (ADR-0017). Reversible until a gc sweep."""
    engine = get_pool(ctx)
    archive_experiment(engine, experiment_hash)
    console.print(
        f"[green]Experiment '{experiment_hash}' archived — its artifacts become"
        " collectible by 'triage gc' unless used elsewhere.[/green]"
    )


@app.command("gc")
def gc_command(
    ctx: typer.Context,
    delete: bool = typer.Option(
        False, "--delete", help="Collect dead artifacts' outputs (default: dry run)."
    ),
    do_purge: bool = typer.Option(
        False,
        "--purge",
        help="Also delete the rows of dead collected/failed artifacts.",
    ),
    min_age: int = typer.Option(
        0, "--min-age", help="Only touch artifacts built at least N days ago."
    ),
) -> None:
    """Garbage-collect artifacts unreachable from any root (ADR-0017).

    Roots: non-archived experiments' used artifacts + predicted models.
    Default is a dry run; --delete collects outputs (rows stay, status
    'collected', rebuild on demand); --purge removes dead collected/failed rows.
    """
    engine = get_pool(ctx)
    candidates = gc_candidates(engine, min_age_days=min_age)

    if not candidates:
        console.print("[green]Nothing to collect — all artifacts are live.[/green]")
    else:
        table = Table(title="Collectible artifacts (dead)", box=box.SIMPLE_HEAVY)
        table.add_column("Kind")
        table.add_column("Artifact")
        table.add_column("Output")
        for row in candidates:
            table.add_row(
                str(row["kind"]), row["artifact_id"][:16] + "…", row["output_ref"] or ""
            )
        console.print(table)

    if not delete and not do_purge:
        console.print(
            "[yellow]Dry run — nothing deleted. Use --delete to collect outputs,"
            " --purge to drop dead collected/failed rows.[/yellow]"
        )
        return

    if delete and candidates:
        external = collect(engine, [row["artifact_id"] for row in candidates])
        console.print(
            f"[green]Collected {len(candidates)} artifact(s); in-PG slices deleted.[/green]"
        )
        if external:
            # storage=None → delete_outputs dispatches per-ref by scheme (local FS / s3://).
            result = delete_outputs(None, external)
            console.print(
                f"[green]Deleted {len(result['deleted'])} file-backed output(s)"
                f" via the storage layer.[/green]"
            )
            for ref in result["absent"]:
                console.print(f"[yellow]  already absent: {ref}[/yellow]")

    if do_purge:
        purged = purge(engine, min_age_days=min_age)
        console.print(f"[green]Purged {len(purged)} dead artifact row(s).[/green]")


def _print_reset(result, bumped: Mapping[str, str]) -> None:
    verb = "Would delete" if result.dry_run else "Deleted"
    table = Table(title=f"{verb} in database {result.database!r}", box=box.SIMPLE_HEAVY)
    table.add_column("Table")
    table.add_column("Rows", justify="right")
    for name, count in result.tables.items():
        table.add_row(f"triage.{name}", f"{count:,}")
    table.add_row("[bold]total[/bold]", f"[bold]{result.total_rows:,}[/bold]")
    console.print(table)
    console.print(f"Kept: {', '.join('triage.' + t for t in result.kept)}")

    shown = 20
    if result.dry_run:
        console.print(f"{len(result.external)} file-backed output(s) would be deleted.")
        for ref in result.external[:shown]:
            console.print(f"  {ref}")
        if len(result.external) > shown:
            console.print(
                f"  … and {len(result.external) - shown} more (--json lists all)"
            )
        console.print(
            "[yellow]Dry run — nothing deleted. Add --yes --confirm"
            f" {result.database} to delete.[/yellow]"
        )
        return
    console.print(
        f"[green]Deleted {len(result.deleted)} file-backed output(s);"
        f" {len(result.absent)} already absent.[/green]"
    )
    for item in result.failed:
        console.print(f"[red]  could not delete {item['ref']}: {item['error']}[/red]")
    for source_name, label in bumped.items():
        console.print(f"[green]Source '{source_name}' pinned at '{label}'.[/green]")


@app.command("reset")
def reset_command(
    ctx: typer.Context,
    all_results: bool = typer.Option(
        False, "--all", help="Every result, plus protected groups and Subsets."
    ),
    before: Optional[datetime] = typer.Option(
        None,
        "--before",
        help="Runs started, and experiments created, before this timestamp"
        " (a naive one is read in the database session's time zone).",
        formats=["%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"],
    ),
    experiments: Optional[List[str]] = typer.Option(
        None,
        "--experiment",
        "-e",
        help="An experiment hash or unique prefix; repeat for several.",
    ),
    yes: bool = typer.Option(
        False, "--yes", help="Delete. Without it the command is a dry run."
    ),
    confirm: Optional[str] = typer.Option(
        None,
        "--confirm",
        help="The database name, required with --yes when stdin is not a terminal.",
    ),
    bump_sources: Optional[str] = typer.Option(
        None,
        "--bump-sources",
        help="After the reset, pin every registered source at this version label.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the summary as JSON."),
) -> None:
    """Delete triage results: experiments, runs, models, matrices, predictions, evaluations.

    Keeps the schema, the source registry, the metric directions and the Alembic
    stamp. A dry run by default; deleting needs --yes and the database name, either
    from --confirm or typed at the prompt. Matrix and model files are deleted after
    the commit through the storage layer that `triage gc --delete` uses.
    """
    from triage.reset import ResetError, ResetScope, delete_external, reset_results

    engine = get_pool(ctx)
    try:
        hashes: tuple[str, ...] = ()
        if experiments:
            with engine.connection() as conn:
                hashes = tuple(_resolve_experiment_hash(conn, e) for e in experiments)
        scope = ResetScope(all=all_results, before=before, experiments=hashes)
        result = reset_results(engine, scope, dry_run=True)
    except ResetError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2)

    def emit(bumped: Mapping[str, str]) -> None:
        if as_json:
            payload = {**result.as_dict(), "bumped": dict(bumped)}
            typer.echo(json.dumps(payload, default=str, indent=2))
        else:
            _print_reset(result, bumped)

    if not yes:
        emit({})
        return

    if confirm is None:
        if not sys.stdin.isatty():
            console.print(
                "[red]Refusing to delete: stdin is not a terminal. Pass --confirm"
                f" {result.database} together with --yes.[/red]"
            )
            raise typer.Exit(code=2)
        if not as_json:
            _print_reset(result, {})
        confirm = typer.prompt(f"Type the database name ({result.database}) to delete")
    if confirm != result.database:
        console.print(
            f"[red]Refusing to delete: --confirm {confirm!r} does not match the"
            f" connected database {result.database!r}.[/red]"
        )
        raise typer.Exit(code=2)

    result = reset_results(engine, scope, dry_run=False)
    delete_external(result)
    bumped: dict[str, str] = {}
    if bump_sources is not None:
        for source in list_sources(engine):
            name = source["source_name"]
            bumped[name] = bump_source(engine, name, bump_sources)

    emit(bumped)
    if result.failed:
        raise typer.Exit(code=1)


# ------------------------------------------------------------------ TUI (lynkeus)
# The cockpit and its headless twins. Every verb here reads the same views the shell's
# screens render (ADR-0012); ``--json`` is for agents and scripts. The adapters live in
# ``triage.tui.adapters``; the shell itself is the lynkeus package (lynkeus ADR-0001).


def _tui_source(ctx: typer.Context):
    from triage.tui.adapters import source_for

    return source_for(require_db_url(ctx))


@app.command("tui")
def tui_command(
    ctx: typer.Context,
    poll: float = typer.Option(
        5.0, "--poll", help="Seconds between refreshes of the active screen (0 = off)."
    ),
    dashboard_url: Optional[str] = typer.Option(
        None,
        "--dashboard-url",
        help="Where `o` opens a run (default: $TRIAGE_DASHBOARD_URL or the local dashboard).",
    ),
) -> None:
    """Open the terminal cockpit: Status · Runs · Data · Query · Actions + the project screens."""
    from triage.tui.app import build_app

    build_app(
        require_db_url(ctx), poll_seconds=poll, dashboard_url=dashboard_url, cli_app=app
    ).run()


@app.command("status")
def status_command(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Print the status as JSON."),
    full: bool = typer.Option(
        False,
        "--full",
        help="With --json: also the Experiments, the config files under the current"
        " directory with each one's experiment hash, the declared Sources and the"
        " triage schema's tables and views — everything an editor front end draws, in"
        " one call.",
    ),
    configs: Optional[List[str]] = typer.Option(
        None,
        "--configs",
        metavar="GLOB",
        help="With --full: where to look for config files, relative to the current"
        " directory (repeatable). Default: every .yaml/.yml file.",
    ),
) -> None:
    """Project status — health, sizes, last runs, pending work — derived from queries."""
    from lynkeus import commands as lk

    from triage.tui.adapters import TriageStatus, project_name

    if full and not as_json:
        console.print("[red]--full is JSON-only; add --json[/red]")
        raise typer.Exit(code=2)
    db_url = require_db_url(ctx)
    if full:
        from triage.overview import DEFAULT_CONFIG_GLOBS, full_status

        payload = full_status(
            db_url, pathlib.Path.cwd(), tuple(configs or DEFAULT_CONFIG_GLOBS)
        )
        console.print_json(json.dumps(payload, default=str))
        return
    lk.status(
        TriageStatus(_tui_source(ctx), project_name(db_url) or "triage-pg"),
        json_out=as_json,
        console=console,
    )


@runs_app.command("list")
def runs_list_command(
    ctx: typer.Context,
    limit: int = typer.Option(20, "--limit", "-n", help="Max runs to print."),
    as_json: bool = typer.Option(False, "--json", help="Print the rows as JSON."),
) -> None:
    """The most recent runs, newest first."""
    from lynkeus import commands as lk

    from triage.tui.adapters import TriageRuns

    lk.runs_list(TriageRuns(_tui_source(ctx)), limit, json_out=as_json, console=console)


@runs_app.command("show")
def runs_show_command(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run id or a unique prefix."),
    as_json: bool = typer.Option(False, "--json", help="Print the detail as JSON."),
) -> None:
    """One run: its row, per-stage progress and metadata."""
    from lynkeus import commands as lk

    from triage.tui.adapters import TriageRuns

    try:
        lk.runs_show(
            TriageRuns(_tui_source(ctx)), run_id, json_out=as_json, console=console
        )
    except LookupError as exc:
        raise typer.BadParameter(str(exc)) from exc


@runs_app.command("tail")
def runs_tail_command(
    ctx: typer.Context,
    run_id: str = typer.Argument(..., help="Run id or a unique prefix."),
    as_json: bool = typer.Option(
        False, "--json", help="One JSON object per event line."
    ),
) -> None:
    """Follow a run's progress (LISTEN run_progress; a finished run replays its counts)."""
    from lynkeus import commands as lk

    from triage.tui.adapters import TriageRuns

    try:
        lk.runs_tail(
            TriageRuns(_tui_source(ctx)), run_id, json_out=as_json, console=console
        )
    except LookupError as exc:
        raise typer.BadParameter(str(exc)) from exc


@app.command("query")
def query_command(
    ctx: typer.Context,
    sql_text: str = typer.Argument(..., metavar="SQL", help="One read-only statement."),
    as_json: bool = typer.Option(
        False, "--json", help="Print the rows as JSON records."
    ),
) -> None:
    """Run one statement inside a read-only transaction and print the rows."""
    from lynkeus import commands as lk

    lk.query(_tui_source(ctx), sql_text, json_out=as_json, console=console)


@experiment_app.command("show")
def experiment_show_command(
    ctx: typer.Context,
    target: str = typer.Argument(
        ...,
        metavar="TARGET",
        help="An experiment config file, or a prefix of an experiment hash.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the object as JSON."),
    runs: int = typer.Option(20, "--runs", help="How many of the newest runs to show."),
    top: int = typer.Option(10, "--top", help="How many leaderboard rows to show."),
) -> None:
    """One Experiment: the plan its config implies, its validation, and its history.

    The plan and the validation need no database (they are what ``analyze-config``
    prints). The history — runs, model groups and the top of the leaderboard — is what
    the database holds for the Experiment, empty when it has not run yet.
    """
    from triage.overview import TargetError, experiment_object

    state = get_state(ctx)
    try:
        payload = experiment_object(
            target, state.db_url, db_error=state.db_error, n_runs=runs, n_top=top
        )
    except TargetError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc
    if as_json:
        console.print_json(json.dumps(payload, default=str))
        return
    _print_experiment_object(payload)


def _print_experiment_object(obj: Mapping[str, Any]) -> None:
    """The ``experiment show`` panels: every number the JSON carries, readable."""
    where = obj["path"] or "stored config (no file)"
    console.print(
        Panel.fit(
            f"[cyan]hash:[/cyan] {obj['experiment_hash']}\n"
            f"[cyan]name:[/cyan] {obj['name'] or '—'}\n"
            f"[cyan]problem_type:[/cyan] {obj['problem_type'] or '—'}"
            f"   [cyan]task_framing:[/cyan] {obj['task_framing'] or '—'}\n"
            f"[cyan]config:[/cyan] {where}",
            title="Experiment",
        )
    )
    validation = obj["validation"]
    lines = [
        f"[red]{e['path']}[/red]: {e['message']}" for e in validation["errors"]
    ] + [f"[yellow]note:[/yellow] {w}" for w in validation["warnings"]]
    console.print(
        Panel.fit(
            "\n".join(lines) or "[green]valid[/green]",
            title="Validation"
            + ("" if validation["valid"] else " — [red]invalid[/red]"),
        )
    )
    plan = obj["plan"]
    if plan is None:
        console.print(f"[red]Cannot plan this config:[/red] {obj['plan_error']}")
    else:
        table = Table(title="Plan", box=box.SIMPLE_HEAVY)
        table.add_column("Statistic")
        table.add_column("Value", justify="right")
        for label, value in (
            ("Temporal splits", plan["n_splits"]),
            ("Distinct as_of dates", plan["n_as_of_dates"]),
            ("Label timespans", ", ".join(plan["label_timespans"]) or "—"),
            ("Matrices to build", plan["n_matrices"]),
            ("Model grid size", plan["grid_size"]),
            ("Model groups", plan["n_model_groups"]),
            ("Feature-group runs", plan["n_runs"]),
            (
                "Feature columns",
                "unknown"
                if plan["n_feature_columns"] is None
                else plan["n_feature_columns"],
            ),
            ("[bold]Models to be trained[/bold]", f"[bold]{plan['n_models']}[/bold]"),
        ):
            table.add_row(label, str(value))
        console.print(table)
        for note in plan["baseline_issues"]:
            console.print(f"[red]baseline:[/red] {note}")
        for note in plan["warnings"]:
            console.print(f"[yellow]note:[/yellow] {note}")
        if plan["feature_error"]:
            console.print(
                f"[yellow]Feature manifest could not be built:[/yellow]"
                f" {plan['feature_error']}"
            )
    database, history = obj["database"], obj["history"]
    if history is None:
        console.print(
            "[dim]History: "
            + (
                "not run yet — no row in triage.experiments."
                if database["connected"]
                else f"database not reachable ({database['detail']})."
            )
            + "[/dim]"
        )
        return
    summary = history["summary"]
    console.print(
        f"[cyan]runs:[/cyan] {summary.get('n_runs')}"
        f"   [cyan]last:[/cyan] {summary.get('last_status') or '—'}"
        f" {summary.get('last_started_at') or ''}"
    )
    runs_table = Table(title="Runs", box=box.SIMPLE_HEAVY)
    for col in ("Run", "State", "Started", "Detail"):
        runs_table.add_column(col)
    for run in history["runs"]:
        runs_table.add_row(
            str(run["run_id"])[:8],
            str(run["state"]),
            str(run["started_at"] or "—"),
            str(run["detail"] or ""),
        )
    console.print(runs_table)
    chosen = history["model_group_metric"]
    if chosen:
        groups = Table(
            title=f"Model groups ({' '.join(filter(None, chosen.values()))})",
            box=box.SIMPLE_HEAVY,
        )
        for col in ("Group", "Algorithm", "Models", "Avg ± σ", "Max regret"):
            groups.add_column(col)
        for r in history["model_groups"]:
            groups.add_row(
                str(r["model_group_id"]),
                str(r["model_type"]).rsplit(".", 1)[-1],
                str(r["n_models"]),
                f"{_fmt(r['avg_value'])} ± {_fmt(r['stddev_value'])}",
                _fmt(r["max_regret"]),
            )
        console.print(groups)
    board = Table(title="Leaderboard (top)", box=box.SIMPLE_HEAVY)
    for col in ("Group", "Model", "Metric", "Param", "As-of", "Value"):
        board.add_column(col)
    for r in history["leaderboard"]:
        board.add_row(
            str(r["model_group_id"]),
            str(r["model_id"]),
            r["metric"],
            r["parameter"],
            str(r["as_of_date"]),
            _fmt(r["value"]),
        )
    console.print(board)


@app.command("serve")
def serve_command(
    ctx: typer.Context,
    host: str = typer.Option("127.0.0.1", "--host", help="Interface to bind."),
    port: int = typer.Option(8000, "--port", help="Port to listen on."),
    reload: bool = typer.Option(
        False, "--reload", help="Restart when the source changes (development)."
    ),
) -> None:
    """Start the dashboard for this project (needs the dashboard extra).

    The dashboard finds its database the way every verb does — database.yaml,
    DATABASE_URL, then PG* — and serves the built web app packaged with triage-pg
    (TRIAGE_DASHBOARD_STATIC overrides it).
    """
    if get_state(ctx).dbfile is not None:
        console.print(
            "[red]serve reads database.yaml / DATABASE_URL / PG*; --dbfile is not passed"
            " to the dashboard[/red]"
        )
        raise typer.Exit(code=2)
    try:
        import uvicorn
    except ImportError as exc:
        console.print(
            "[red]the dashboard needs the dashboard extra:"
            " uv add 'triage-pg\\[dashboard]'[/red]"
        )
        raise typer.Exit(code=1) from exc
    uvicorn.run("triage.dashboard.app:app", host=host, port=port, reload=reload)


@actions_app.command("list")
def actions_list_command(
    as_json: bool = typer.Option(False, "--json", help="Print the palette as JSON."),
) -> None:
    """Every action the palette offers: just recipes (cwd) + triage verbs."""
    from lynkeus import commands as lk

    from triage.tui.adapters import TriageActions

    lk.actions_list(TriageActions(cli_app=app), json_out=as_json, console=console)


@actions_app.command("run", context_settings={"allow_extra_args": True})
def actions_run_command(
    ctx: typer.Context,
    name: str = typer.Argument(
        ..., help="Action name, e.g. 'just test' or 'triage gc'."
    ),
) -> None:
    """Run one action as a subprocess, stream its output, exit with its code."""
    from lynkeus import commands as lk

    from triage.tui.adapters import TriageActions

    code = lk.actions_run(TriageActions(cli_app=app), name, ctx.args, console=console)
    if code != 0:
        raise typer.Exit(code)


# ---------------------------------------------------------------------------- triage plot
# The figures come from triage.plots, which imports matplotlib: it is imported inside the
# commands, never at module level, so `triage --help` and every other command stay as
# fast as they were.

#: ``--stat`` of the crosstab plots → the statistic the readers rank by.
_PLOT_STATS = {"mean": "mean", "nonzero": "nonzero_rate"}

_OUTPUT_HELP = "The file to write: .svg, .png or .pdf, by extension. Default: {}."


def _plot_stat(value: str) -> str:
    if value not in _PLOT_STATS:
        raise typer.BadParameter(
            f"{value!r} is not a crosstab statistic — expected {' | '.join(_PLOT_STATS)}"
        )
    return _PLOT_STATS[value]


def _plot_fail(message: str, code: int) -> NoReturn:
    # markup off: a reader's message may hold brackets rich would read as styles
    console.print(message, style="red", markup=False, highlight=False, soft_wrap=True)
    raise typer.Exit(code=code)


def _latest_test_date(pool: DictRowPool, model_id: int) -> Optional[date]:
    """The test date a model's curve defaults to, resolved here so the figure names it."""
    with pool.connection() as conn:
        return returned_row(
            conn.execute(
                "select max(as_of_date) as d from triage.predictions"
                " where model_id = %(m)s and split_kind = 'test'",
                {"m": model_id},
            ).fetchone()  # an aggregate select always yields one row
        )["d"]


def _write_plot(
    ctx: typer.Context,
    output: Optional[pathlib.Path],
    default_name: str,
    draw: Callable[[DictRowPool], PlotResult],
    models: Sequence[Optional[int]] = (),
) -> None:
    """Draw, write and report one figure, with the plot commands' exit codes.

    0: written. 1: the database holds nothing to draw (the message names the command
    that creates it). 2: bad input — an unknown model, model group or Subset, an
    unsupported extension, more series than the cap — or the figure could not be
    drawn or written (the database unreachable, the file not writable, a crash).
    """
    import psycopg

    from triage.plots import NothingToDraw, output_format

    path = output if output is not None else pathlib.Path(default_name)
    try:
        output_format(path)
    except ValueError as exc:
        _plot_fail(str(exc), 2)
    pool = get_pool(ctx)
    try:
        ids = [m for m in models if m is not None]
        if ids:
            with pool.connection() as conn:
                known = {
                    r["model_id"]
                    for r in conn.execute(
                        "select model_id from triage.models"
                        " where model_id = any(%(ids)s)",
                        {"ids": ids},
                    ).fetchall()
                }
            unknown = [m for m in ids if m not in known]
            if unknown:
                _plot_fail(
                    f"No model with id {', '.join(map(str, unknown))} — list a model"
                    " group's models with: triage models <experiment> --group <id>",
                    2,
                )
        try:
            result = draw(pool)
            written = result.save(path)
        except NothingToDraw as exc:
            _plot_fail(str(exc), 1)
        except ValueError as exc:  # NotFoundError, an ambiguous prefix, the series cap
            _plot_fail(str(exc), 2)
    except typer.Exit:
        raise
    except (psycopg.Error, OSError) as exc:
        _plot_fail(f"The figure could not be drawn or written: {exc}", 2)
    except Exception as exc:
        # Exit 1 means "nothing to draw, run this command first", so a crash must not
        # fall through to Typer's default exit code. Log the traceback, then exit 2.
        logger.exception(f"triage plot failed writing {path}")
        _plot_fail(f"The figure could not be drawn or written: {exc}", 2)
    finally:
        pool.close()
    typer.echo(f"wrote {written}")
    typer.echo(result.summary)


@plot_app.command("curve")
def plot_curve(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    as_of_date: Optional[str] = typer.Option(
        None,
        "--date",
        callback=_plot_date,
        help="Test as_of_date (YYYY-MM-DD). Default: the model's latest test date.",
    ),
    subset: Optional[List[str]] = typer.Option(
        None,
        "--subset",
        help="A Subset by name or subset_hash (a prefix is enough), drawn next to"
        " everyone and ranked among its own members. Repeat for several.",
    ),
    compare: Optional[int] = typer.Option(
        None,
        "--compare",
        help="A second model drawn at the same test date: the constant-prior floor, or"
        " another model group's model.",
    ),
    points: int = typer.Option(
        101,
        "--points",
        help="Points per curve: evenly spaced shares of the population, plus the exact"
        " row of each configured cut.",
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("curve-MODEL.svg")
    ),
) -> None:
    """Precision and recall over the population selected, per Subset or model.

    One series per population — everyone and each --subset, each ranked among its own
    members — and per model when --compare is given, each with its base rate.
    Classification and regression_ranking models (positive means outcome > 0).
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        day = as_of_date
        if day is None:
            latest = _latest_test_date(pool, model_id)
            if latest is None:
                raise plots.NothingToDraw(
                    f"Model {model_id} has no test predictions — the curve is drawn over"
                    " one scored test date. Score it first: triage run <config>."
                )
            day = latest.isoformat()
        return plots.curve(pool, model_id, day, subset or (), compare, points)

    _write_plot(ctx, output, f"curve-{model_id}.svg", draw, [model_id, compare])


@plot_app.command("curve-dates")
def plot_curve_dates(
    ctx: typer.Context,
    model_group_id: int = typer.Argument(..., callback=natural_number),
    subset: Optional[str] = typer.Option(
        None,
        "--subset",
        help="Draw one Subset (name or subset_hash prefix) instead of everyone.",
    ),
    points: int = typer.Option(101, "--points", help="Points per curve."),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("curve-dates-GROUP.svg")
    ),
) -> None:
    """A model group's curve on each test date: is the ranking stable over time?

    One precision curve per test date, and each date's base rate beside them.
    Classification and regression_ranking groups (positive means outcome > 0).
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.curve_dates(pool, model_group_id, subset or "", points)

    _write_plot(ctx, output, f"curve-dates-{model_group_id}.svg", draw)


@plot_app.command("error-rules")
def plot_error_rules(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    as_of_date: Optional[str] = typer.Option(
        None,
        "--date",
        callback=_plot_date,
        help="Test as_of_date (YYYY-MM-DD). Default: the latest date with leaves.",
    ),
    parameter: Optional[str] = typer.Option(
        None,
        "--parameter",
        "-p",
        help="The cut the trees were fitted at. Default: the only one persisted.",
    ),
    kind: Optional[str] = typer.Option(
        None,
        "--kind",
        callback=_leaf_kind,
        help="fp | fn | confusion | abs-error | beats-baseline: a kind the model's"
        " problem type has. Default: the fp and fn trees, else the kind persisted.",
    ),
    top: int = typer.Option(
        12, "--top", callback=natural_number, help="Leaves drawn per kind."
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("error-rules-MODEL.svg")
    ),
) -> None:
    """A model's error-tree leaves with the most errors, against the population rate.

    One panel per kind of leaf. The dashed line is the kind's error rate over the whole
    population at the cut — for fp leaves, 1 − precision@k. An abs-error bar is the
    leaf's mean |e|, against the date's population MAE.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.error_rules(pool, model_id, as_of_date, parameter, kind, top)

    _write_plot(ctx, output, f"error-rules-{model_id}.svg", draw, [model_id])


@plot_app.command("leaves")
def plot_leaves(
    ctx: typer.Context,
    model_group_id: int = typer.Argument(..., callback=natural_number),
    parameter: Optional[str] = typer.Option(
        None,
        "--parameter",
        "-p",
        help="The cut the trees were fitted at. Omit it for a regression group's"
        " abs-error leaves.",
    ),
    max_error: Optional[float] = typer.Option(
        None,
        "--max-error",
        min=0.0,
        help="The suspicious zone's largest wrong share (default 0.02); for abs-error"
        " leaves, its largest mean |e| over the population MAE (default 0.1).",
    ),
    min_support: int = typer.Option(
        30, "--min-support", min=1, help="The suspicious zone's fewest rows."
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("leaves-GROUP.svg")
    ),
) -> None:
    """Every fp and confusion leaf of a model group: are any suspiciously right?

    Leaves by the share the model gets wrong and by size, with the suspicious zone
    (--max-error, --min-support) shaded and the count inside it stated. Without -p, a
    regression group's abs-error leaves; a group whose type has none of the kinds the
    cut reads exits 2.
    """

    cut = "" if parameter is None else parameter
    zone = max_error if max_error is not None else (0.1 if cut == "" else 0.02)

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.leaves(pool, model_group_id, cut, zone, min_support)

    _write_plot(ctx, output, f"leaves-{model_group_id}.svg", draw)


@plot_app.command("recurrence")
def plot_recurrence(
    ctx: typer.Context,
    model_group_id: int = typer.Argument(..., callback=natural_number),
    parameter: Optional[str] = typer.Option(
        None,
        "--parameter",
        "-p",
        help="The cut the trees were fitted at. Default: no cut for abs-error, the"
        " latest baseline for beats-baseline; required for the classification kinds.",
    ),
    kind: Optional[str] = typer.Option(
        None,
        "--kind",
        callback=_leaf_kind,
        help="fp | fn | confusion | abs-error | beats-baseline: a kind the group's"
        " problem type has. Default: its first (fp, or abs-error for a regression"
        " group).",
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("recurrence-GROUP.svg")
    ),
) -> None:
    """Which error rules recur across a model group's test dates?

    One row per rule signature (features and split directions, without thresholds), one
    column per test date.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        # the group's type first: a cut is no help for a kind it has no leaves of
        read = _recurrence_kind(pool, model_group_id, kind, "plot recurrence")
        if parameter is None and read in ("fp", "fn", "confusion"):
            _plot_fail(
                f"--kind {read} needs the cut its trees were fitted at: pass -p", 2
            )
        cut = "" if parameter is None and read == "abs_error" else parameter
        return plots.recurrence(pool, model_group_id, cut, read)

    _write_plot(ctx, output, f"recurrence-{model_group_id}.svg", draw)


@plot_app.command("crosstabs")
def plot_crosstabs(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    parameter: Optional[str] = typer.Option(
        None,
        "--parameter",
        "-p",
        help="The top-k cut. Default: the only one persisted.",
    ),
    as_of_date: Optional[str] = typer.Option(
        None,
        "--date",
        callback=_plot_date,
        help="Prediction as_of_date (YYYY-MM-DD). Default: the latest persisted.",
    ),
    stat: str = typer.Option(
        "mean",
        "--stat",
        callback=_plot_stat,
        help="mean (the ratio of means, log axis) | nonzero (the share nonzero, list"
        " against rest).",
    ),
    compare: Optional[int] = typer.Option(
        None,
        "--compare",
        help="A second model, read for the same features, cut and date.",
    ),
    top: int = typer.Option(
        15, "--top", callback=natural_number, help="Features drawn."
    ),
    feature: Optional[list[str]] = typer.Option(
        None,
        "--feature",
        help="Draw only this feature (its exact name); repeat for several. Replaces"
        " --top.",
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("crosstabs-MODEL.svg")
    ),
) -> None:
    """The features that most distinguish a model's list from the rest.

    --stat mean draws the ratio of means on a log axis; --stat nonzero the share of
    entities with a nonzero value, on the list and off it. --compare reads a second
    model for the same features. --feature draws the named features only.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.crosstabs(
            pool,
            model_id,
            parameter,
            as_of_date,
            stat,
            compare,
            top,
            features=feature or (),
        )

    _write_plot(ctx, output, f"crosstabs-{model_id}.svg", draw, [model_id, compare])


@plot_app.command("crosstabs-dates")
def plot_crosstabs_dates(
    ctx: typer.Context,
    model_group_id: int = typer.Argument(..., callback=natural_number),
    parameter: Optional[str] = typer.Option(
        None,
        "--parameter",
        "-p",
        help="The top-k cut. Default: the only one persisted.",
    ),
    stat: str = typer.Option(
        "mean",
        "--stat",
        callback=_plot_stat,
        help="mean (the ratio of means) | nonzero (nonzero rate, list minus rest).",
    ),
    top: int = typer.Option(
        4,
        "--top",
        callback=natural_number,
        help="Features drawn: those the latest list separates most (at most 8).",
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("crosstabs-dates-GROUP.svg")
    ),
) -> None:
    """The same crosstab on each of a model group's test dates."""

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.crosstabs_dates(pool, model_group_id, parameter, stat, top)

    _write_plot(ctx, output, f"crosstabs-dates-{model_group_id}.svg", draw)


@plot_app.command("overlap")
def plot_overlap(
    ctx: typer.Context,
    group_a: int = typer.Argument(..., callback=natural_number),
    group_b: int = typer.Argument(..., callback=natural_number),
    parameter: Optional[str] = typer.Option(
        None, "--parameter", "-p", help="The top-k cut."
    ),
    sweep: Optional[str] = typer.Option(
        None,
        "--sweep",
        callback=_cuts,
        help="Draw the Jaccard index against k over these cuts instead of one, e.g."
        " 50_abs,100_abs,200_abs,500_abs.",
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("overlap-GROUP_A-GROUP_B.svg")
    ),
) -> None:
    """Do two model groups flag the same entities?

    The Jaccard index of their top-k lists and the rank correlation of their scores, on
    each test date both scored. Models are paired by training window. With --sweep, the
    Jaccard index against k, one line per pair of models and date. Pass -p or --sweep.
    """
    if (parameter is None) == (sweep is None):
        _plot_fail("Pass one of --parameter (one cut) or --sweep (several cuts).", 2)
    cut = parameter or ""  # set whenever --sweep is not

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        if sweep is not None:
            return plots.overlap_sweep(pool, group_a, group_b, sweep)
        return plots.overlap(pool, group_a, group_b, cut)

    _write_plot(ctx, output, f"overlap-{group_a}-{group_b}.svg", draw)


@plot_app.command("calibration")
def plot_calibration(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    bins: int = typer.Option(
        10,
        "--bins",
        callback=natural_number,
        help="Score buckets. Tied scores share one bucket.",
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("calibration-MODEL.svg")
    ),
) -> None:
    """Does the model's score match what its rows realized?

    Mean score against the realized rate (a classifier) or the mean outcome (the
    regression types) per score bucket, on the latest evaluated test date, with the
    score = outcome diagonal. A survival model's is triage plot survival-calibration.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.calibration(pool, model_id, bins)

    _write_plot(ctx, output, f"calibration-{model_id}.svg", draw, [model_id])


@plot_app.command("scores")
def plot_scores(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("scores-MODEL.svg")
    ),
) -> None:
    """How the model's test scores spread.

    A histogram over every test date: over [0, 1] with the positives for a classifier,
    over the model's own score range otherwise. A survival model's bars split the rows
    with an observed event from the censored ones.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.scores(pool, model_id)

    _write_plot(ctx, output, f"scores-{model_id}.svg", draw, [model_id])


@plot_app.command("gains")
def plot_gains(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    as_of_date: Optional[str] = typer.Option(
        None,
        "--date",
        callback=_plot_date,
        help="Test as_of_date (YYYY-MM-DD). Default: the model's latest evaluated test"
        " date.",
    ),
    points: int = typer.Option(
        100,
        "--points",
        callback=natural_number,
        help="Cuts of the ranking after k = 0.",
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("gains-MODEL.svg")
    ),
) -> None:
    """How much of the outcome the model's top k hold: the cumulative-gains curve.

    The share of the labeled outcome against the share of the scored rows selected, with
    the random-ranking diagonal, and the lift on a second axis. Classification,
    regression and regression_ranking models; undefined for a negative outcome.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.gains(pool, model_id, as_of_date, points)

    _write_plot(ctx, output, f"gains-{model_id}.svg", draw, [model_id])


@plot_app.command("forecast-actual")
def plot_forecast_actual(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("forecast-actual-MODEL.svg")
    ),
) -> None:
    """Forecast against outcome, as a hexbin on log1p axes with the diagonal.

    Over every labeled test row, at most 200,000 of them (a sample by entity beyond that).
    Regression and regression_ranking models only.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.forecast_actual(pool, model_id)

    _write_plot(ctx, output, f"forecast-actual-{model_id}.svg", draw, [model_id])


@plot_app.command("residuals")
def plot_residuals(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("residuals-MODEL.svg")
    ),
) -> None:
    """Residual (forecast − outcome) against the forecast, as a hexbin.

    Regression and regression_ranking models only.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.residuals(pool, model_id)

    _write_plot(ctx, output, f"residuals-{model_id}.svg", draw, [model_id])


@plot_app.command("bias")
def plot_bias(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    by: str = typer.Option(
        "date",
        "--by",
        callback=_residual_cut,
        help="date | band | sbc | cold-start | subset:NAME.",
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("bias-MODEL.svg")
    ),
) -> None:
    """Mean forecast − outcome per test date, or per segment pooled over the dates.

    Regression and regression_ranking models only.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.bias(pool, model_id, by)

    _write_plot(ctx, output, f"bias-{model_id}.svg", draw, [model_id])


@plot_app.command("forecast-time")
def plot_forecast_time(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    cut: str = typer.Option(
        "band",
        "--cut",
        callback=_residual_cut,
        help="band | sbc | cold-start | subset:NAME: one panel per segment.",
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("forecast-time-MODEL.svg")
    ),
) -> None:
    """Σ forecast and Σ outcome per test date, one panel per segment.

    Regression and regression_ranking models only.
    """
    if cut == "date":
        _plot_fail(
            "--cut date draws one panel; use triage plot bias MODEL --by date", 2
        )

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.forecast_time(pool, model_id, cut)

    _write_plot(ctx, output, f"forecast-time-{model_id}.svg", draw, [model_id])


@plot_app.command("segments")
def plot_segments(
    ctx: typer.Context,
    model_group_id: int = typer.Argument(..., callback=natural_number),
    baseline: Optional[int] = typer.Option(
        None,
        "--baseline",
        callback=_optional_natural,
        help="The baseline group. Default: the lowest MAE on the shared rows.",
    ),
    cut: str = typer.Option(
        "all", "--cut", help="band | sbc | cold-start | subset:NAME | all."
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("segments-GROUP.svg")
    ),
) -> None:
    """MAE per segment for a regression model group and its baseline, as paired dots.

    On the rows both groups scored, as triage postmodel baseline computes them.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.segments(pool, model_group_id, baseline, cut)

    _write_plot(ctx, output, f"segments-{model_group_id}.svg", draw)


@plot_app.command("win-consistency")
def plot_win_consistency(
    ctx: typer.Context,
    model_group_id: int = typer.Argument(..., callback=natural_number),
    baseline: Optional[int] = typer.Option(
        None,
        "--baseline",
        callback=_optional_natural,
        help="The baseline group. Default: the lowest MAE on the shared rows.",
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("win-consistency-GROUP.svg")
    ),
) -> None:
    """Entities by the test dates the model won, against the count expected by chance.

    A model whose wins land on the same entities every date has more entities at 0 and
    at every date than the chance curve.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.win_consistency(pool, model_group_id, baseline)

    _write_plot(ctx, output, f"win-consistency-{model_group_id}.svg", draw)


@plot_app.command("importance")
def plot_importance(
    ctx: typer.Context,
    model_group_id: int = typer.Argument(..., callback=natural_number),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("importance-GROUP.svg")
    ),
) -> None:
    """Each feature family's share of the importance, across a model group's train ends.

    One stacked bar per model in training order: the seven largest families and the rest.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.importance(pool, model_group_id)

    _write_plot(ctx, output, f"importance-{model_group_id}.svg", draw)


_HORIZON_HELP = (
    "The horizon of the persisted set (label duration units). Default: the one computed"
    " most recently."
)
_SURVIVAL_DATE_HELP = (
    "Test as_of_date (YYYY-MM-DD). Default: the latest computed at the horizon."
)


@plot_app.command("km")
def plot_km(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    horizon: Optional[float] = typer.Option(
        None, "--horizon", callback=_optional_positive, help=_HORIZON_HELP
    ),
    as_of_date: Optional[str] = typer.Option(
        None, "--date", callback=_plot_date, help=_SURVIVAL_DATE_HELP
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("km-MODEL.svg")
    ),
) -> None:
    """Do the model's risk groups separate? Kaplan-Meier curves by risk tertile.

    Beside them, the KM probability of the event by the horizon per risk decile, against
    the population's. Reads what triage postmodel survival persisted. Survival models.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.km(pool, model_id, horizon, as_of_date)

    _write_plot(ctx, output, f"km-{model_id}.svg", draw, [model_id])


@plot_app.command("brier")
def plot_brier(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    horizon: Optional[float] = typer.Option(
        None, "--horizon", callback=_optional_positive, help=_HORIZON_HELP
    ),
    as_of_date: Optional[str] = typer.Option(
        None, "--date", callback=_plot_date, help=_SURVIVAL_DATE_HELP
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None, "--output", "-o", help=_OUTPUT_HELP.format("brier-MODEL.svg")
    ),
) -> None:
    """How far is the model's predicted survival from the outcome? Brier(t) over time.

    Beside it, the Brier of the training Kaplan-Meier, which knows nothing of the
    features. Needs an estimator with predict_survival_function. Survival models.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.brier(pool, model_id, horizon, as_of_date)

    _write_plot(ctx, output, f"brier-{model_id}.svg", draw, [model_id])


@plot_app.command("survival-calibration")
def plot_survival_calibration(
    ctx: typer.Context,
    model_id: int = typer.Argument(..., callback=natural_number),
    horizon: Optional[float] = typer.Option(
        None, "--horizon", callback=_optional_positive, help=_HORIZON_HELP
    ),
    as_of_date: Optional[str] = typer.Option(
        None, "--date", callback=_plot_date, help=_SURVIVAL_DATE_HELP
    ),
    output: Optional[pathlib.Path] = typer.Option(
        None,
        "--output",
        "-o",
        help=_OUTPUT_HELP.format("survival-calibration-MODEL.svg"),
    ),
) -> None:
    """Does the model's S(horizon) match what was observed? Predicted against KM.

    Per decile of predicted survival at the horizon, with the diagonal, ICI and E50.
    Needs an estimator with predict_survival_function. Survival models.
    """

    def draw(pool: DictRowPool) -> PlotResult:
        from triage import plots

        return plots.survival_calibration(pool, model_id, horizon, as_of_date)

    _write_plot(ctx, output, f"survival-calibration-{model_id}.svg", draw, [model_id])


def execute() -> None:
    app()


if __name__ == "__main__":  # pragma: no cover — the TUI's `python -m` fallback
    execute()
