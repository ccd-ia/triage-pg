"""Import the scores of a model triage-pg did not train (#84).

A model trained elsewhere (a network on its own infrastructure, a pretrained relational
model, a policy) still produces one score per ``(entity_id, as_of_date)``, which is all the
score → rank → evaluate spine reads (ADR-0010). :func:`import_predictions` registers such
scores against an existing Experiment, so in-PG evaluation, audition, the bias metrics and
the diagnostics read them next to the models triage-pg trained, on the same labels, rows
and cuts. ADR-0038 records the choices below and what each one rejected.

What an import is
-----------------
* **A Run of the Experiment** with ``purpose = 'import'`` (migration 0045). It is one more
  attempt at the Experiment's problem (ADR-0022).
* **One model group**, ``model_type = 'external.<NAME>'``, with the declared parameters as
  its hyperparameters and an empty feature list. The name and the parameters are the whole
  group identity: triage-pg has no estimator to hash.
* **One model per split.** A row belongs to the split whose test ``as_of_date`` it carries.
  The splits, with their train and test matrices, are those of a *reference Run* of the
  Experiment (its latest completed one unless named). The model row points at that split's
  train matrix, which gives it the split's train end and label timespan, and its
  Predictions carry the split's test matrix, which is what pins the Experiment's labels
  for evaluation (``triage.population_ranks``, ``triage.label_source``).
* **No estimator.** ``models.artifact_uri`` is null. The commands that need the fitted
  estimator refuse the model and say why (:func:`require_estimator`).
* **One Experiment.** The model's identity holds the Experiment's hash beside the group's
  name, its parameters and the split's train matrix. Two Experiments can share matrices
  (the same problem written in two forms), and each must keep its own imported models
  (ADR-0022, ADR-0037). A model stays with the Run that first imported it: a later import
  is recorded as a use of it (``triage.run_artifacts``), as a cache hit is.

What triage-pg checks, and what it cannot
-----------------------------------------
Every row must be a ``(entity_id, as_of_date)`` of the Experiment's Cohort at a test date,
so a score can never enter for an entity the Cohort does not hold. Cohort rows the file
does not score are *not* filled in: the model abstains on them, its Coverage falls below 1,
and the import reports the counts (``require_complete`` refuses instead). A null or
non-finite score is an abstention too.

triage-pg **cannot** check that the external model respected the split: that it saw nothing
knowable on or after the row's ``as_of_date`` and trained on nothing after the split's
train end. Assigning a row to a split is the importer's claim.

Importing the same group again appends Predictions with a later ``scored_at`` under the same
models (ADR-0006); every reader takes the latest score per row. The second file must score
every row the group's models already hold, at every date and in every split, or the old and
new scores would be ranked together. The rows computed from the earlier scores (evaluations,
bias rows, persisted diagnostics) are deleted, and the new scores are evaluated.

Everything an import writes, but its Run row, is one transaction: an import that fails
leaves a failed Run and nothing else.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, LiteralString, NamedTuple, cast

import polars as pl
from psycopg import Connection, sql
from psycopg.rows import DictRow

from triage.adapters.bias import ingest_protected_groups, validate_bias_config
from triage.adapters.model import (
    MODEL_KIND,
    _canonical_hyperparameters,
    _model_group_hash,
    _reconstruct_derivation,
    _select_or_insert_model_group,
    evaluate_dates,
)
from triage.adapters.run import (
    _mark_run,
    _record_run_plan,
    _refresh_leaderboard,
    _resolve_metric_config,
    experiment_hash_for,
)
from triage.adapters.subsets import register_subsets
from triage.artifacts import (
    _notify_run_progress,
    begin_artifact,
    mark_built,
    record_use,
)
from triage.component.catwalk.prediction_ranking import record_predictions
from triage.derivation import Derivation, as_uuid, derive
from triage.logging import get_logger
from triage.reset import SCORE_DERIVED_TABLES
from triage.util.db import DictRowPool, returned_row
from triage.util.sql import subquery_template_error

logger = get_logger(__name__)

__all__ = [
    "EXTERNAL_PREFIX",
    "ImportRefused",
    "ImportResult",
    "ImportedDate",
    "NoFittedEstimator",
    "Split",
    "assign_splits",
    "import_predictions",
    "is_imported",
    "read_scores",
    "require_estimator",
]

#: ``model_groups.model_type`` of an imported group is this prefix and the group's name.
EXTERNAL_PREFIX = "external."

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*", re.ASCII)
_RUN_PREFIX = re.compile(r"[0-9a-fA-F-]+")
_KEYS = ("entity_id", "as_of_date")
_TRAIN_END = "train_end_time"
_SHOWN = 5


class ImportRefused(ValueError):
    """The file, the model group name or the target Experiment cannot be imported."""


class NoFittedEstimator(ValueError):
    """A command that needs the fitted estimator was asked about an imported model."""


def is_imported(model_type: str | None, artifact_uri: str | None) -> bool:
    """Whether a model was imported: an ``external.`` group and no stored estimator."""
    return (model_type or "").startswith(EXTERNAL_PREFIX) and not artifact_uri


def require_estimator(
    model_id: int, model_type: str | None, artifact_uri: str | None, consequence: str
) -> None:
    """Refuse an imported model for a command that needs its fitted estimator.

    Args:
        model_id: the model asked about.
        model_type: its group's ``model_type``.
        artifact_uri: its ``models.artifact_uri``.
        consequence: what cannot be done without the estimator, as the end of the message.

    Raises:
        NoFittedEstimator: the model was imported.
    """
    if is_imported(model_type, artifact_uri):
        raise NoFittedEstimator(
            f"model {model_id} ({model_type}) was imported with triage"
            f" import-predictions: triage-pg holds its scores and no fitted estimator,"
            f" so {consequence}"
        )


@dataclass(frozen=True)
class Split:
    """One split of the reference Run: where a test date's rows are registered."""

    train_end_time: date
    training_label_timespan: str
    test_label_timespan: str
    test_dates: tuple[date, ...]
    train_matrix_artifact_id: str
    test_matrix_artifact_id: str
    train_matrix_uuid: str
    test_matrix_uuid: str
    cohort_artifact_id: str = ""
    labels_artifact_id: str = ""
    source_pins: Mapping[str, str | None] = field(default_factory=dict)


@dataclass(frozen=True)
class ImportedDate:
    """What one test date of the import holds."""

    as_of_date: date
    train_end_time: date
    model_id: int
    n_scored: int
    n_abstained: int
    n_cohort: int


@dataclass(frozen=True)
class ImportResult:
    """What :func:`import_predictions` returns."""

    run_id: str
    experiment_hash: str
    reference_run_id: str
    model_group_id: int
    model_type: str
    model_ids: list[int]
    dates: list[ImportedDate]
    num_predictions: int
    num_evaluations: int
    num_bias_metrics: int
    metric_config: dict[str, Any]
    skipped_test_dates: list[date]
    num_stale_rows_removed: int = 0

    def as_json(self) -> dict[str, Any]:
        """The result with its dates as ISO strings."""
        return json.loads(json.dumps(asdict(self), default=str))


# ------------------------------------------------------------------------ the file


def read_scores(db_engine: DictRowPool, source: Path) -> pl.DataFrame:
    """The rows to import: a Parquet file, or the result of a ``.sql`` file's query.

    The query is one SELECT. It runs against the project database wrapped as a subquery,
    in a read-only transaction, so a statement or a function that writes fails.

    Raises:
        ImportRefused: the file does not exist, is neither ``.parquet`` nor ``.sql``, or
            its query is empty, holds a ``;`` or returns no rows.
    """
    if not source.is_file():
        raise ImportRefused(f"{source} is not a file")
    suffix = source.suffix.lower()
    if suffix == ".parquet":
        return pl.read_parquet(source)
    if suffix == ".sql":
        query = source.read_text().strip().rstrip(";").rstrip()
        if not query:
            raise ImportRefused(f"{source} is empty")
        error = subquery_template_error(f"the query in {source}", query + "\n")
        if error:
            raise ImportRefused(error)
        with db_engine.connection() as conn, conn.transaction():
            conn.execute("set transaction read only")
            # cast: the user's own SELECT, read-only by the transaction — deliberately
            # dynamic SQL, so LiteralString cannot apply.
            rows = conn.execute(
                cast(LiteralString, f"select * from (\n{query}\n) as imported_scores")
            ).fetchall()
        if not rows:
            raise ImportRefused(f"the query in {source} returned no rows")
        # every row, not the first hundred: a score can be null for long, then a number
        return pl.DataFrame([dict(row) for row in rows], infer_schema_length=None)
    raise ImportRefused(
        f"{source}: expected a .parquet file, or a .sql file whose query returns"
        " entity_id, as_of_date, score"
    )


def _as_date_column(frame: pl.DataFrame, column: str) -> pl.DataFrame:
    """``column`` as a Date: a date, a midnight timestamp or an ISO ``YYYY-MM-DD`` string."""
    dtype = frame.schema[column]
    if dtype == pl.Date:
        return frame
    if isinstance(dtype, pl.Datetime):
        as_date = pl.col(column).dt.date()
        if frame.filter(pl.col(column) != as_date.cast(dtype)).height:
            raise ImportRefused(
                f"{column} holds a time of day — an as_of_date is a date; cast it in"
                " the file"
            )
        return frame.with_columns(as_date.alias(column))
    if dtype == pl.String:
        try:
            return frame.with_columns(pl.col(column).str.to_date("%Y-%m-%d"))
        except pl.exceptions.PolarsError as exc:
            raise ImportRefused(
                f"{column} must hold dates (YYYY-MM-DD): {exc}"
            ) from exc
    raise ImportRefused(f"{column} must be a date column, got {dtype}")


def _normalize(scores: pl.DataFrame) -> pl.DataFrame:
    """The file as ``entity_id`` (Int64), ``as_of_date`` (Date), ``score`` (Float64, null
    for an abstention) and, when given, ``train_end_time`` (Date).

    Raises:
        ImportRefused: a column is missing or of the wrong type, a key is null, a row is
            repeated, or there are no rows.
    """
    missing = [c for c in (*_KEYS, "score") if c not in scores.columns]
    if missing:
        raise ImportRefused(
            f"the file has no {', '.join(missing)} column — it must hold entity_id,"
            f" as_of_date and score (found: {', '.join(scores.columns) or 'nothing'})"
        )
    dates = ["as_of_date", *([_TRAIN_END] if _TRAIN_END in scores.columns else [])]
    wanted = ["entity_id", *dates, "score"]
    ignored = [c for c in scores.columns if c not in wanted]
    if ignored:
        logger.warning(f"import: ignoring column(s) {', '.join(ignored)} of the file")
    frame = scores.select(wanted)
    if frame.height == 0:
        raise ImportRefused("the file holds no rows")

    if not frame.schema["entity_id"].is_integer():
        raise ImportRefused(
            f"entity_id must be an integer column, got {frame.schema['entity_id']} —"
            " cast it (::bigint in a query)"
        )
    for column in ("entity_id", *dates):
        nulls = frame.get_column(column).null_count()
        if nulls:
            raise ImportRefused(f"{nulls} row(s) of the file have no {column}")
    for column in dates:
        frame = _as_date_column(frame, column)
    if not frame.schema["score"].is_numeric():
        raise ImportRefused(
            f"score must be a numeric column, got {frame.schema['score']}"
        )
    frame = frame.with_columns(
        pl.col("entity_id").cast(pl.Int64),
        pl.col("score").cast(pl.Float64),
    ).with_columns(
        pl.when(pl.col("score").is_finite()).then(pl.col("score")).alias("score")
    )

    repeated = frame.filter(pl.struct(_KEYS).is_duplicated())
    if repeated.height:
        first = repeated.row(0, named=True)
        raise ImportRefused(
            f"{repeated.height} row(s) of the file give more than one score to one"
            f" (entity_id, as_of_date), e.g. entity {first['entity_id']} at"
            f" {first['as_of_date']} — a model group holds one score per row"
        )
    return frame


# ------------------------------------------------------------------- rows to splits


def _listed(values: Sequence[Any]) -> str:
    shown = ", ".join(str(v) for v in list(values)[:_SHOWN])
    return shown + (", …" if len(values) > _SHOWN else "")


def assign_splits(frame: pl.DataFrame, splits: Sequence[Split]) -> pl.DataFrame:
    """``frame`` with the ``train_end_time`` of the split each row belongs to.

    A row belongs to the split whose test dates hold its ``as_of_date``. When two splits
    test the same date, the file must name the split in a ``train_end_time`` column.

    Raises:
        ImportRefused: a date is no test date, is tested by several splits and the file
            has no ``train_end_time``, or the named split does not test it.
    """
    pairs = pl.DataFrame(
        [
            {"as_of_date": d, _TRAIN_END: s.train_end_time}
            for s in splits
            for d in s.test_dates
        ],
        schema={"as_of_date": pl.Date, _TRAIN_END: pl.Date},
    )
    test_dates = sorted(set(pairs.get_column("as_of_date").to_list()))
    file_dates = frame.get_column("as_of_date").unique().to_list()

    unknown = sorted(set(file_dates) - set(test_dates))
    if unknown:
        raise ImportRefused(
            f"{_listed(unknown)}: not a test as_of_date of the Experiment's splits"
            f" (its test dates: {_listed(test_dates)}). Only test rows are imported"
        )

    if _TRAIN_END in frame.columns:
        wrong = (
            frame.join(pairs, on=["as_of_date", _TRAIN_END], how="anti")
            .select("as_of_date", _TRAIN_END)
            .unique()
            .sort("as_of_date", _TRAIN_END)
        )
        if wrong.height:
            first = wrong.row(0, named=True)
            ends = sorted({s.train_end_time for s in splits})
            raise ImportRefused(
                f"no split of the Experiment ends training on {first[_TRAIN_END]} and"
                f" tests {first['as_of_date']} ({wrong.height} such date(s) in the"
                f" file; train ends: {_listed(ends)})"
            )
        return frame

    shared = (
        pairs.filter(pl.col("as_of_date").is_in(file_dates))
        .group_by("as_of_date")
        .agg(pl.col(_TRAIN_END).sort())
        .filter(pl.col(_TRAIN_END).list.len() > 1)
        .sort("as_of_date")
    )
    if shared.height:
        first = shared.row(0, named=True)
        raise ImportRefused(
            f"{first['as_of_date']} is a test date of the splits that end training on"
            f" {_listed(first[_TRAIN_END])} ({shared.height} such date(s) in the file):"
            " add a train_end_time column that names the split of each row"
        )
    return frame.join(pairs, on="as_of_date", how="left")


def _resolve_reference_run(
    db_engine: DictRowPool, experiment_hash: str, reference_run_id: str | None
) -> str:
    """The Run whose splits and matrices the import registers against."""
    with db_engine.connection() as conn:
        if reference_run_id is not None:
            if not _RUN_PREFIX.fullmatch(reference_run_id):
                raise ImportRefused(f"{reference_run_id!r} is not a Run id")
            rows = conn.execute(
                "select run_id::text as run_id, experiment_hash from triage.runs"
                " where run_id::text like %(p)s",
                {"p": reference_run_id.lower() + "%"},
            ).fetchall()
            if len(rows) != 1:
                raise ImportRefused(
                    f"{len(rows)} Runs match {reference_run_id!r} — list an Experiment's"
                    " Runs with: triage runs list"
                )
            if rows[0]["experiment_hash"] != experiment_hash:
                raise ImportRefused(
                    f"Run {rows[0]['run_id'][:8]} is not a Run of Experiment"
                    f" {experiment_hash[:12]}"
                )
            return rows[0]["run_id"]
        row = conn.execute(
            "select r.run_id::text as run_id from triage.runs r"
            " where r.experiment_hash = %(h)s and r.purpose = 'experiment'"
            "   and r.status = 'completed'"
            "   and exists (select 1 from triage.run_artifacts ra"
            "                 join triage.matrices mx on mx.artifact_id = ra.artifact_id"
            "                where ra.run_id = r.run_id and mx.matrix_kind = 'test')"
            " order by r.started_at desc limit 1",
            {"h": experiment_hash},
        ).fetchone()
    if row is None:
        raise ImportRefused(
            f"Experiment {experiment_hash[:12]} has no completed Run with test matrices"
            " — run it first (triage run CONFIG): an import is registered on the"
            " splits a Run built"
        )
    return row["run_id"]


def _iso_dates(values: Sequence[str]) -> tuple[date, ...]:
    return tuple(sorted(date.fromisoformat(str(v)[:10]) for v in values))


def _splits_of(db_engine: DictRowPool, run_id: str) -> list[Split]:
    """The splits of a Run: each test matrix it used, with its train matrix, Cohort and labels."""
    with db_engine.connection() as conn:
        rows = conn.execute(
            "select tm.artifact_id as test_id, tm.matrix_uuid::text as test_uuid,"
            "       tm.label_timespan::text as test_timespan,"
            "       ta.config -> 'as_of_dates' as test_dates,"
            "       trm.artifact_id as train_id, trm.matrix_uuid::text as train_uuid,"
            "       trm.label_timespan::text as train_timespan,"
            "       tra.config -> 'as_of_dates' as train_dates, tra.source_pins,"
            "       (select min(p.artifact_id) from triage.artifact_inputs i"
            "          join triage.artifacts p on p.artifact_id = i.parent_id"
            "         where i.artifact_id = tm.artifact_id and p.kind = 'cohort') as cohort_id,"
            "       (select min(p.artifact_id) from triage.artifact_inputs i"
            "          join triage.artifacts p on p.artifact_id = i.parent_id"
            "         where i.artifact_id = tm.artifact_id and p.kind = 'labels') as labels_id"
            " from triage.run_artifacts ra"
            " join triage.matrices tm on tm.artifact_id = ra.artifact_id"
            "                        and tm.matrix_kind = 'test'"
            " join triage.artifacts ta on ta.artifact_id = tm.artifact_id"
            " join triage.artifact_inputs ai on ai.artifact_id = tm.artifact_id"
            " join triage.matrices trm on trm.artifact_id = ai.parent_id"
            "                         and trm.matrix_kind = 'train'"
            " join triage.artifacts tra on tra.artifact_id = trm.artifact_id"
            " where ra.run_id = %(r)s",
            {"r": run_id},
        ).fetchall()
    splits = [
        Split(
            train_end_time=max(_iso_dates(r["train_dates"])),
            training_label_timespan=r["train_timespan"],
            test_label_timespan=r["test_timespan"],
            test_dates=_iso_dates(r["test_dates"]),
            train_matrix_artifact_id=r["train_id"],
            test_matrix_artifact_id=r["test_id"],
            train_matrix_uuid=r["train_uuid"],
            test_matrix_uuid=r["test_uuid"],
            cohort_artifact_id=r["cohort_id"] or "",
            labels_artifact_id=r["labels_id"] or "",
            source_pins=dict(r["source_pins"] or {}),
        )
        for r in rows
        if r["cohort_id"] and r["labels_id"]
    ]
    splits.sort(key=lambda s: s.train_end_time)
    ends = [s.train_end_time for s in splits]
    repeated = sorted({e for e in ends if ends.count(e) > 1})
    if repeated:
        raise ImportRefused(
            f"Run {run_id[:8]} has several splits that end training on"
            f" {_listed(repeated)} (more than one label timespan): import-predictions"
            " names a split by its train end only"
        )
    return splits


# -------------------------------------------------------------------- the checks


def _cohort_check(
    db_engine: DictRowPool, split: Split, rows: pl.DataFrame
) -> dict[date, int]:
    """The Cohort's size at each of the split's dates in ``rows``.

    Raises:
        ImportRefused: a row is not in the Experiment's Cohort, or the Cohort's rows at a
            date are no longer in the database.
    """
    dates = sorted(set(rows.get_column("as_of_date").to_list()))
    with db_engine.connection() as conn:
        sizes = {
            r["as_of_date"]: r["n"]
            for r in conn.execute(
                "select as_of_date, count(*) as n from triage.cohorts"
                " where cohort_hash = %(h)s and as_of_date = any(%(d)s) group by 1",
                {"h": split.cohort_artifact_id, "d": dates},
            ).fetchall()
        }
        gone = [d for d in dates if d not in sizes]
        if gone:
            raise ImportRefused(
                f"the Experiment's Cohort has no rows at {_listed(gone)} in the database"
                " (collected by triage gc?) — re-run the Experiment before importing"
            )
        outside = conn.execute(
            "select s.entity_id, s.as_of_date, count(*) over () as n"
            " from unnest(%(e)s::bigint[], %(d)s::date[]) as s(entity_id, as_of_date)"
            " where not exists (select 1 from triage.cohorts c"
            "                    where c.cohort_hash = %(h)s"
            "                      and c.entity_id = s.entity_id"
            "                      and c.as_of_date = s.as_of_date)"
            " order by s.as_of_date, s.entity_id limit %(shown)s",
            {
                "h": split.cohort_artifact_id,
                "e": rows.get_column("entity_id").to_list(),
                "d": rows.get_column("as_of_date").to_list(),
                "shown": _SHOWN,
            },
        ).fetchall()
    if outside:
        examples = ", ".join(
            f"entity {r['entity_id']} at {r['as_of_date']}" for r in outside
        )
        raise ImportRefused(
            f"{outside[0]['n']} row(s) of the file are not in the Experiment's Cohort"
            f" ({examples}{', …' if outside[0]['n'] > len(outside) else ''}). A score"
            " is imported only for an (entity_id, as_of_date) the Cohort holds"
        )
    return sizes


def _dropped_by_reimport(
    db_engine: DictRowPool, model_hash: str, scored: pl.DataFrame | None
) -> int:
    """Rows this model already holds a score for, at any date, that ``scored`` lacks.

    ``None`` is a split the file leaves out: every row the model holds is dropped.
    """
    with db_engine.connection() as conn:
        return returned_row(
            conn.execute(
                "select count(*) as n from ("
                "   select distinct p.entity_id, p.as_of_date"
                "   from triage.predictions p"
                "   join triage.models m on m.model_id = p.model_id"
                "   where m.model_hash = %(h)s and p.split_kind = 'test') old"
                " where not exists ("
                "   select 1 from unnest(%(e)s::bigint[], %(d)s::date[])"
                "            as s(entity_id, as_of_date)"
                "   where s.entity_id = old.entity_id and s.as_of_date = old.as_of_date)",
                {
                    "h": model_hash,
                    "e": [] if scored is None else scored["entity_id"].to_list(),
                    "d": [] if scored is None else scored["as_of_date"].to_list(),
                },
            ).fetchone()
        )["n"]


def _parameters(parameters: Mapping[str, Any] | None) -> dict[str, Any]:
    """The declared parameters, checked: string keys, JSON scalar values."""
    declared = dict(parameters or {})
    for key, value in declared.items():
        scalar = value is None or isinstance(value, (bool, int, str))
        finite = isinstance(value, float) and math.isfinite(value)
        if not isinstance(key, str) or not key or not (scalar or finite):
            raise ImportRefused(
                f"parameter {key!r}={value!r}: a parameter is a name and one text,"
                " number or true/false value"
            )
    return _canonical_hyperparameters(declared)


# ---------------------------------------------------------------------- the import


@dataclass(frozen=True)
class _SplitImport:
    """One split's rows of the file, checked and ready to write."""

    split: Split
    rows: pl.DataFrame
    cohort_sizes: dict[date, int]
    derivation: Derivation
    model_config: dict[str, Any]

    @property
    def scored(self) -> pl.DataFrame:
        """The rows with a score; the others are abstentions."""
        return self.rows.filter(pl.col("score").is_not_null())


@dataclass(frozen=True)
class _Evaluation:
    """How each imported model is evaluated: what a run reads from the config."""

    metric_config: dict[str, Any]
    bias_config: Mapping[str, Any] | None
    subsets_config: Sequence[Mapping[str, Any]]


def _experiment_evaluation(
    db_engine: DictRowPool,
    experiment_hash: str,
    experiment_config: Mapping[str, Any] | None,
) -> _Evaluation:
    """The Experiment's metric set, bias block and Subsets, from its config when given.

    Raises:
        ImportRefused: no such Experiment, or the config describes another one.
    """
    with db_engine.connection() as conn:
        experiment = conn.execute(
            "select problem_type::text as problem_type from triage.experiments"
            " where experiment_hash = %(h)s",
            {"h": experiment_hash},
        ).fetchone()
    if experiment is None:
        raise ImportRefused(
            f"no Experiment {experiment_hash[:12]} in this database — list them with:"
            " triage status"
        )
    config = dict(experiment_config or {})
    if experiment_config is not None:
        described = experiment_hash_for(experiment_config)
        if described != experiment_hash:
            raise ImportRefused(
                f"the config describes Experiment {described[:12]}, not"
                f" {experiment_hash[:12]}: its cohort, label or temporal config differs"
            )
    bias_config = config.get("bias_config")
    if bias_config is not None:
        validate_bias_config(bias_config)
    return _Evaluation(
        metric_config=_resolve_metric_config(config, experiment["problem_type"], None),
        bias_config=bias_config,
        subsets_config=(config.get("evaluation") or {}).get("subsets") or [],
    )


def _checked_splits(
    db_engine: DictRowPool,
    experiment_hash: str,
    frame: pl.DataFrame,
    splits: Sequence[Split],
    model_type: str,
    declared: Mapping[str, Any],
    require_complete: bool,
) -> list[_SplitImport]:
    """The file's rows per split, after every check that reads the database.

    Nothing is written here, so a refused import leaves no row behind. Every split of the
    reference Run is visited, the ones the file leaves out included: a model of the group
    that already holds scores there would keep them.

    Raises:
        ImportRefused: a row outside the Cohort, a Cohort row without a score under
            ``require_complete``, or rows of an earlier import the file no longer scores.
    """
    rows_of = {
        train_end: rows
        for (train_end,), rows in frame.partition_by(_TRAIN_END, as_dict=True).items()
    }
    checked: list[_SplitImport] = []
    dropped = 0
    for split in splits:
        # The Experiment is part of the identity: two Experiments can share a train matrix,
        # and each keeps its own imported models (ADR-0022, ADR-0037).
        model_config = {
            "class_path": model_type,
            "hyperparameters": dict(declared),
            "feature_list": [],
            "imported": True,
            "experiment_hash": experiment_hash,
        }
        # No engine version: no engine of triage-pg's computed these scores (ADR-0016). The
        # external library's version enters identity only when declared as a parameter.
        derivation = derive(
            kind=MODEL_KIND,
            config=model_config,
            parents=[
                _reconstruct_derivation(
                    db_engine, split.train_matrix_artifact_id, "train matrix"
                )
            ],
            source_pins=split.source_pins,
        )
        rows = rows_of.get(split.train_end_time)
        if rows is None:
            dropped += _dropped_by_reimport(db_engine, derivation.id, None)
            continue
        cohort_sizes = _cohort_check(db_engine, split, rows)
        item = _SplitImport(split, rows, cohort_sizes, derivation, model_config)
        scored = item.scored
        if require_complete:
            n_scored = dict(scored.group_by("as_of_date").len().iter_rows())
            for as_of_date, n_cohort in sorted(cohort_sizes.items()):
                missing = n_cohort - n_scored.get(as_of_date, 0)
                if missing:
                    raise ImportRefused(
                        f"{missing} of the {n_cohort} Cohort row(s) at {as_of_date} have"
                        " no score in the file (--require-complete)"
                    )
        dropped += _dropped_by_reimport(db_engine, derivation.id, scored)
        checked.append(item)
    if dropped:
        raise ImportRefused(
            f"{dropped} row(s) that an earlier import of {model_type} scored have no"
            " score in this file: they would keep the score of the earlier import and"
            " be ranked with the new ones. Score every row the earlier file scored, at"
            " every date, or import under another --model-group name"
        )
    return checked


def _open_run(db_engine: DictRowPool, experiment_hash: str, profile: str) -> str:
    with db_engine.connection() as conn:
        run_id = str(
            returned_row(
                conn.execute(
                    "insert into triage.runs (experiment_hash, profile, status, purpose)"
                    " values (%(h)s, %(profile)s, 'started', 'import') returning run_id",
                    {"h": experiment_hash, "profile": profile},
                ).fetchone()
            )["run_id"]
        )
        _notify_run_progress(conn, run_id, "run", "started")
    return run_id


class _OneTransaction:
    """One open connection, offered as the pool the adapters take.

    The model, Prediction and evaluation writers each open ``pool.connection()`` and commit
    on leaving it. Handed this instead, they all write on the import's own connection, so
    the import commits once, or not at all.
    """

    def __init__(self, conn: Connection[DictRow]) -> None:
        self._conn = conn

    @contextmanager
    def connection(self) -> Iterator[Connection[DictRow]]:
        yield self._conn


def _model_of(
    db_engine: DictRowPool, run_id: str, model_group_id: int, item: _SplitImport
) -> tuple[int, bool]:
    """The split's imported model, registered when it is new.

    An existing model keeps its row as it is, ``run_id`` included: it stays with the Run
    that first imported it (ADR-0037), and this Run is recorded as a use of it.

    Returns:
        The model id, and whether an earlier import had registered it.
    """
    split, derivation = item.split, item.derivation
    select = "select model_id from triage.models where model_hash = %(h)s"
    with db_engine.connection() as conn:
        existing = conn.execute(select, {"h": derivation.id}).fetchone()
    if existing is not None:
        return existing["model_id"], True

    begin_artifact(
        db_engine,
        derivation,
        kind=MODEL_KIND,
        config=item.model_config,
        source_pins=split.source_pins,
        run_id=run_id,
        parents=[split.train_matrix_artifact_id],
    )
    with db_engine.connection() as conn:
        conn.execute(
            "insert into triage.models"
            " (model_group_id, model_hash, run_id, train_matrix_uuid, train_end_time,"
            "  training_label_timespan, artifact_format, feature_list)"
            " values (%(group)s, %(h)s, %(run)s, %(train)s, %(train_end)s,"
            "  cast(%(timespan)s as interval), null, '{}')"
            # a concurrent import of the same model wins: its row is read below, unchanged
            " on conflict (model_hash) do nothing",
            {
                "group": model_group_id,
                "h": derivation.id,
                "run": run_id,
                "train": as_uuid(split.train_matrix_artifact_id),
                "train_end": split.train_end_time,
                "timespan": split.training_label_timespan,
            },
        )
        model_id = returned_row(conn.execute(select, {"h": derivation.id}).fetchone())[
            "model_id"
        ]
    mark_built(db_engine, derivation.id, kind=MODEL_KIND, run_id=run_id)
    return model_id, False


def _delete_score_derived_rows(db_engine: DictRowPool, model_id: int) -> int:
    """Delete what was computed from a model's earlier scores; return the rows deleted.

    ``triage.evaluate_model`` upserts only the metrics it is asked for, so a second import
    with fewer metrics, cuts or Subsets would leave rows of the first scores beside the new
    ones. The persisted diagnostics describe the earlier list in the same way.
    """
    removed = 0
    with db_engine.connection() as conn:
        for table in SCORE_DERIVED_TABLES:
            removed += conn.execute(
                sql.SQL("delete from {} where model_id = %(m)s").format(
                    sql.Identifier("triage", table)
                ),
                {"m": model_id},
            ).rowcount
    return removed


class _Written(NamedTuple):
    """What one split's import wrote, and the rows of earlier scores it deleted."""

    model_id: int
    predictions: int
    evaluations: int
    bias_metrics: int
    stale_rows_removed: int


def _register_split(
    db_engine: DictRowPool,
    run_id: str,
    model_group_id: int,
    item: _SplitImport,
    evaluation: _Evaluation,
    subset_hashes: Sequence[str],
) -> _Written:
    """Write one split: its model, its Predictions and their evaluation."""
    split, derivation = item.split, item.derivation
    model_id, imported_before = _model_of(db_engine, run_id, model_group_id, item)
    removed = _delete_score_derived_rows(db_engine, model_id) if imported_before else 0
    # The usage edges keep the Cohort, the labels and both matrices live for GC while the
    # Experiment is not archived (ADR-0017); the predicted model is a root by itself.
    record_use(
        db_engine,
        run_id,
        [
            split.cohort_artifact_id,
            split.labels_artifact_id,
            split.train_matrix_artifact_id,
            split.test_matrix_artifact_id,
            derivation.id,
        ],
    )
    scored = item.scored
    num_predictions = record_predictions(
        db_engine,
        model_id,
        "test",
        scored.select(*_KEYS, "score").to_dicts(),
        # the test matrix of the split pins the Experiment's labels for evaluation
        matrix_uuid=split.test_matrix_uuid,
    )
    bias = evaluation.bias_config or {}
    num_evaluations, num_bias = evaluate_dates(
        db_engine,
        model_id,
        sorted(set(scored.get_column("as_of_date").to_list())),
        split.test_label_timespan,
        metric_config=evaluation.metric_config,
        subset_hashes=("", *subset_hashes),
        bias_parameter=bias.get("parameter"),
        bias_ref_groups=bias.get("ref_groups"),
        bias_tau=bias.get("tau", 0.8),
    )
    return _Written(model_id, num_predictions, num_evaluations, num_bias, removed)


def _date_report(item: _SplitImport, model_id: int) -> list[ImportedDate]:
    per_date = item.rows.group_by("as_of_date").agg(
        pl.col("score").is_not_null().sum().alias("n_scored"),
        pl.col("score").is_null().sum().alias("n_abstained"),
    )
    return [
        ImportedDate(
            as_of_date=row["as_of_date"],
            train_end_time=item.split.train_end_time,
            model_id=model_id,
            n_scored=row["n_scored"],
            n_abstained=row["n_abstained"],
            n_cohort=item.cohort_sizes[row["as_of_date"]],
        )
        for row in per_date.iter_rows(named=True)
    ]


def import_predictions(
    db_engine: DictRowPool,
    experiment_hash: str,
    model_group: str,
    scores: pl.DataFrame,
    *,
    reference_run_id: str | None = None,
    parameters: Mapping[str, Any] | None = None,
    experiment_config: Mapping[str, Any] | None = None,
    require_complete: bool = False,
    profile: str = "local",
    source: str | None = None,
) -> ImportResult:
    """Register externally computed test scores against an Experiment, and evaluate them.

    Args:
        db_engine: the project database.
        experiment_hash: the full hash of the Experiment the scores answer.
        model_group: the name of the imported model group, one word
            (``[A-Za-z][A-Za-z0-9_-]*``); its ``model_type`` is ``external.<name>``.
        scores: ``entity_id``, ``as_of_date``, ``score`` and optionally
            ``train_end_time`` (see :func:`assign_splits`). A null or non-finite score is
            an abstention.
        reference_run_id: the Run (id or unique prefix) whose splits and matrices the
            rows are registered on; ``None`` takes the Experiment's latest completed Run.
        parameters: descriptive parameters of the external model (its size, its
            library's version). They are the group's hyperparameters and enter its
            identity: other parameters make another group. Pass a version as text, so
            that ``'3.10'`` and ``'3.1'`` stay two values.
        experiment_config: the Experiment's config. Its ``evaluation`` and ``bias_config``
            blocks are applied as a run applies them. ``None`` evaluates the problem
            type's default metric set and no bias metrics.
        require_complete: refuse when a Cohort row of an imported date has no score.
        profile: ``'local'`` | ``'cloud'`` for the Run row.
        source: where the scores came from, recorded on the Run's plan.

    Returns:
        The import Run, the model group and its models, and the counts per test date.

    Raises:
        ImportRefused: before anything is written — an unknown Experiment or Run, a
            config of another Experiment, a bad name, parameter or file, a row outside
            the Cohort or the test dates, or a re-import that drops rows scored before.
        Exception: a failure while writing (a bias or Subset query, the evaluation). The
            transaction is rolled back and the Run is marked ``failed``.
    """
    if not _NAME.fullmatch(model_group or ""):
        raise ImportRefused(
            f"{model_group!r} is not a model group name: use one word of ASCII letters,"
            " digits, _ and -, starting with a letter (e.g. KumoRelational-large)"
        )
    model_type = EXTERNAL_PREFIX + model_group
    declared = _parameters(parameters)
    evaluation = _experiment_evaluation(db_engine, experiment_hash, experiment_config)

    reference = _resolve_reference_run(db_engine, experiment_hash, reference_run_id)
    splits = _splits_of(db_engine, reference)
    if not splits:
        raise ImportRefused(
            f"Run {reference[:8]} has no test matrix with a Cohort and labels — name"
            " another Run with --run"
        )
    frame = assign_splits(_normalize(scores), splits)
    checked = _checked_splits(
        db_engine,
        experiment_hash,
        frame,
        splits,
        model_type,
        declared,
        require_complete,
    )

    imported_dates = sorted(set(frame.get_column("as_of_date").to_list()))
    skipped = sorted(
        {d for item in checked for d in item.split.test_dates} - set(imported_dates)
    )
    if skipped:
        logger.warning(
            f"import: the file holds no row for {len(skipped)} test date(s) of the splits"
            f" it covers ({_listed(skipped)}); {model_type} has no evaluation there"
        )

    # The Run row and its plan are committed first, so a failed import still says what
    # was attempted. Everything else is one transaction, the Run's 'completed' included.
    run_id = _open_run(db_engine, experiment_hash, profile)
    _record_run_plan(
        db_engine,
        run_id,
        {
            "n_splits": len(checked),
            "n_matrices": 0,
            "n_model_groups": 1,
            "n_models": len(checked),
            "estimator_types": [model_type],
            "attempt": {
                "imported": {
                    "model_group": model_group,
                    "parameters": declared,
                    "source": source,
                    "reference_run_id": reference,
                    "n_rows": frame.height,
                }
            },
            "compute": {"cpu_count": os.cpu_count(), "profile": profile},
        },
    )
    report: list[ImportedDate] = []
    written: list[_Written] = []
    try:
        with db_engine.connection() as conn:
            # cast: the writers ask a pool only for connection(), which this provides
            writes = cast(DictRowPool, cast(object, _OneTransaction(conn)))
            if evaluation.bias_config is not None:
                ingest_protected_groups(
                    writes, evaluation.bias_config["query"], imported_dates
                )
            subset_hashes = [
                s["subset_hash"]
                for s in register_subsets(
                    writes, evaluation.subsets_config, imported_dates
                )
            ]
            model_group_id = _select_or_insert_model_group(
                writes,
                group_hash=_model_group_hash(model_type, declared, []),
                class_path=model_type,
                hyperparameters=declared,
                feature_list=[],
            )
            for item in checked:
                split = _register_split(
                    writes, run_id, model_group_id, item, evaluation, subset_hashes
                )
                written.append(split)
                report += _date_report(item, split.model_id)
            _mark_run(writes, run_id, "completed")
    except Exception as exc:
        _mark_run(db_engine, run_id, "failed", error=str(exc))
        logger.error(f"Import Run {run_id[:8]}… failed, nothing was written: {exc}")
        raise

    _refresh_leaderboard(db_engine)
    model_ids = [w.model_id for w in written]
    num_predictions = sum(w.predictions for w in written)
    num_evaluations = sum(w.evaluations for w in written)
    num_removed = sum(w.stale_rows_removed for w in written)
    if num_removed:
        logger.info(
            f"import: deleted {num_removed} evaluation, bias and diagnostic row(s)"
            f" computed from the earlier scores of {model_type}"
        )
    incomplete = [d for d in report if d.n_scored < d.n_cohort]
    if incomplete:
        logger.warning(
            f"import: {model_type} scores fewer rows than the Cohort holds at"
            f" {len(incomplete)} of {len(report)} date(s); it abstains on the rest, so"
            " its top-k cuts rank fewer rows than the other groups' — compare on the"
            " common rows (triage audition --common-rows)"
        )
    logger.info(
        f"Imported {model_type}: {len(model_ids)} model(s), {num_predictions}"
        f" prediction(s), {num_evaluations} evaluation(s) under Run {run_id[:8]}…"
    )
    return ImportResult(
        run_id=run_id,
        experiment_hash=experiment_hash,
        reference_run_id=reference,
        model_group_id=model_group_id,
        model_type=model_type,
        model_ids=model_ids,
        dates=sorted(report, key=lambda d: (d.as_of_date, d.train_end_time)),
        num_predictions=num_predictions,
        num_evaluations=num_evaluations,
        num_bias_metrics=sum(w.bias_metrics for w in written),
        metric_config=dict(evaluation.metric_config),
        skipped_test_dates=skipped,
        num_stale_rows_removed=num_removed,
    )
