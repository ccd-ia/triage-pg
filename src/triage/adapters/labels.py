"""Greenfield label builder — runs the derivation-DAG lifecycle (ADR-0013/0015, ADR-0010).

A label is a forward-looking target per ``(entity_id, as_of_date, label_timespan)``. Labels
*depend on* the cohort (they are computed over the same roster), so the labels artifact
carries the cohort artifact as its single parent — that ``triage.artifact_inputs`` edge is
the "labels-depend-on-cohort" provenance, and it makes the label derivation hash chain over
the cohort's identity (a cohort change rebuilds labels).

The label-query columns follow ``problem_type`` (ADR-0010, CLAUDE.md gotcha):

* ``classification`` / ``regression_ranking`` / ``regression`` -> ``entity_id, outcome``
* ``survival`` -> ``entity_id, duration, event_observed``

The query is templated SQL with two placeholders, ``{as_of_date}`` and ``{label_timespan}``;
it is wrapped as a subquery and projected into ``triage.labels``. ``{as_of_date}`` is
substituted as a bare quoted literal (``'2014-01-01'``) and ``{label_timespan}`` as
``interval '6 months'``; a query that does date arithmetic must cast the date explicitly
(``date {as_of_date} + {label_timespan}``) — an untyped literal next to ``+ interval`` is
otherwise read as an interval. Lifecycle mirrors
:mod:`triage.adapters.cohort`: derive -> cache_hit -> begin_artifact -> populate -> mark_built
-> record_use, with mark_failed + re-raise on any error (fail fast).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import LiteralString, cast, Any

from triage.util.db import DictRowPool
from triage.util.sql import subquery_template_error

from triage.artifacts import (
    begin_artifact,
    cache_hit,
    get_artifact,
    mark_built,
    mark_failed,
    record_use,
)
from triage.derivation import Derivation, derive, engine_versions_for
from triage.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "build_labels",
    "label_value_columns",
    "render_label_query",
    "LABELS_KIND",
    "LABELS_OUTPUT_REF",
]

LABELS_KIND = "labels"
LABELS_OUTPUT_REF = "triage.labels"

# problem_type -> the label-query output columns it must supply (besides entity_id),
# and the matching triage.labels target columns.
_OUTCOME_TYPES = frozenset({"classification", "regression_ranking", "regression"})
_SURVIVAL_TYPE = "survival"

_REQUIRED_PLACEHOLDERS = ("{as_of_date}", "{label_timespan}")

# How many distinct outcome values a label error lists.
_MAX_OUTCOMES_SHOWN = 5


def _validate_template(label_query_template: str) -> None:
    for placeholder in _REQUIRED_PLACEHOLDERS:
        if placeholder not in label_query_template:
            raise ValueError(
                f"label_query_template must contain the {placeholder} placeholder"
                + " (CLAUDE.md label-query contract); got: "
                + repr(label_query_template)
            )
    message = subquery_template_error("label_query_template", label_query_template)
    if message is not None:
        raise ValueError(message)


def label_value_columns(problem_type: str) -> tuple[str, ...]:
    """The value columns a label query must return besides ``entity_id`` (ADR-0010).

    ``outcome`` for the outcome types, ``duration, event_observed`` for survival.
    """
    if problem_type in _OUTCOME_TYPES:
        return ("outcome",)
    if problem_type == _SURVIVAL_TYPE:
        return ("duration", "event_observed")
    raise ValueError(
        f"unknown problem_type {problem_type!r}; expected one of"
        + f" {sorted(_OUTCOME_TYPES) + [_SURVIVAL_TYPE]} (ADR-0010)"
    )


def _label_projection(problem_type: str) -> tuple[str, str]:
    """Return (target_columns, select_columns) for ``problem_type`` (ADR-0010).

    Both share the ``cohort_hash``/``as_of_date``/``label_timespan`` keys; they differ
    only in which value columns the wrapped subquery is expected to supply.
    """
    values = label_value_columns(problem_type)
    return (
        "label_hash, entity_id, as_of_date, label_timespan, " + ", ".join(values),
        "%(label_hash)s, sub.entity_id, %(as_of_date)s,"
        + " cast(%(label_timespan)s as interval), "
        + ", ".join(f"sub.{column}" for column in values),
    )


def _reject_non_binary_labels(db_engine: DictRowPool, label_hash: str) -> None:
    """Refuse a classification labels artifact whose outcome is not a 0/1 label (#84).

    The ranking spine scores one positive class, and the in-PG metrics read the outcome as
    0/1: precision@k counts ``outcome > 0`` as the positive, and the base rate is the mean
    of ``outcome``. Two cases would therefore give wrong numbers without a word:

    * more than two distinct values (a multi-class target): the third value is merged into
      one of the two sides;
    * one or two values in another coding (1/2, 0/2, -1/1): the readings above disagree
      about which rows are positive.

    NULL outcomes are not counted. A label where every row is 0, or every row is 1, passes.

    Raises:
        ValueError: the artifact's non-null ``outcome`` has more than two distinct values,
            or a value other than 0 and 1.
    """
    with db_engine.connection() as conn:
        row = conn.execute(
            "select count(*) as n_values,"
            + " count(*) filter (where d.outcome not in (0, 1)) as n_not_binary,"
            + " (array_agg(d.outcome order by d.outcome))[1:%(shown)s] as first_values"
            + " from (select distinct outcome from triage.labels"
            + "       where label_hash = %(h)s and outcome is not null) d",
            {"h": label_hash, "shown": _MAX_OUTCOMES_SHOWN},
        ).fetchone()
    # count(*) without GROUP BY always returns one row; the guard is for the type checker.
    if row is None or row["n_not_binary"] == 0:
        return
    n_values = int(row["n_values"])
    shown = ", ".join(f"{v:g}" for v in row["first_values"])
    if n_values > _MAX_OUTCOMES_SHOWN:
        shown += ", …"
    if n_values > 2:
        raise ValueError(
            f"problem_type 'classification': the label query returned {n_values} distinct"
            + f" outcome values ({shown}) — triage-pg scores binary classification only,"
            + " and a multi-class target would be scored as the largest class label against"
            + " the rest. Binarize the label in label_config.query (outcome 1 for the"
            + " category of interest, 0 otherwise) and run one experiment per category"
        )
    raise ValueError(
        f"problem_type 'classification': the label query returned outcome values ({shown})"
        + " — a classification outcome must be 0 or 1. The metrics count outcome > 0 as the"
        + " positive and take the base rate as the mean of outcome, so another coding gives"
        + " wrong numbers without an error. Write the label as 0/1 in label_config.query,"
        + " for example `(<condition>)::integer as outcome`"
    )


def render_label_query(template: str, as_of_date: date, label_timespan: str) -> str:
    """Render the label template for one ``(as_of_date, label_timespan)``, as the builder does.

    ``{as_of_date}`` becomes a quoted literal (``'2014-01-01'``) and ``{label_timespan}``
    becomes ``interval '6 months'``. The result is plain SQL with no parameter markers: a
    caller that wraps it in a parameterized statement must double any literal ``%`` itself
    (see :func:`build_labels`), while a bare SELECT run without parameters needs no doubling.
    The leakage check (:mod:`triage.diagnostics.leakage`) runs this same rendering.
    """
    return template.format(
        as_of_date=f"'{as_of_date}'",
        label_timespan=f"interval '{label_timespan}'",
    )


def build_labels(
    db_engine: DictRowPool,
    run_id: str,
    cohort_artifact_id: str,
    label_query_template: str,
    as_of_dates: Sequence[date],
    label_timespans: Sequence[str],
    problem_type: str,
    config: Mapping[str, Any],
    source_pins: Mapping[str, str | None] | None = None,
    policy: str = "exact",
) -> str:
    """Build (or reuse) the labels artifact and return its ``artifact_id``.

    The labels artifact's single parent is the cohort artifact (``cohort_artifact_id``):
    that edge encodes labels-depend-on-cohort and chains the labels identity over the
    cohort's. Populates ``triage.labels`` for every ``(as_of_date, label_timespan)`` pair,
    routing columns by ``problem_type`` (ADR-0010).

    Args:
        db_engine: project-database engine (greenfield ``triage.*`` schema).
        run_id: the owning run; must already exist (FK).
        cohort_artifact_id: the parent cohort artifact (must already be built).
        label_query_template: SELECT returning ``entity_id`` plus the outcome columns
            dictated by ``problem_type``; carries ``{as_of_date}`` and
            ``{label_timespan}`` placeholders.
        as_of_dates: the split's ``as_of_times``.
        label_timespans: the label horizons (e.g. ``['6 months']``).
        problem_type: ADR-0010 discriminator selecting the outcome vs survival columns.
        config: the labels' own canonical config slice (enters identity).
        source_pins: declared-source -> version pins (volatile if unpinned).
        policy: cache lookup policy ('exact' default).

    Returns:
        The labels ``artifact_id`` (== ``triage.labels.label_hash``).
    """
    _validate_template(label_query_template)
    if not as_of_dates:
        raise ValueError("build_labels requires at least one as_of_date")
    if not label_timespans:
        raise ValueError("build_labels requires at least one label_timespan")
    target_columns, select_columns = _label_projection(problem_type)

    parent = get_artifact(db_engine, cohort_artifact_id)
    if parent is None:
        raise ValueError(
            f"cohort artifact {cohort_artifact_id!r} does not exist — build the cohort"
            + " before its labels (the labels->cohort edge requires the parent row)"
        )
    # The parent's identity is what chains into the labels hash. Reconstruct just enough
    # of its Derivation (id + cacheability) so derive() can fold it in; logical_id is
    # carried through for the fallback policy chain (ADR-0016).
    cohort_derivation = Derivation(
        id=parent["artifact_id"],
        logical_id=parent["logical_id"],
        cacheable=parent["cacheable"],
    )

    # The dates/timespans/projection ARE identity (mirrors build_cohort): the rows are
    # materialized exactly for this (as_of_dates × label_timespans) grid with the
    # problem_type's column projection, so a different grid or projection must be a cache
    # MISS, never a silent partial reuse.
    canonical_config = {
        **dict(config),
        "as_of_dates": sorted(d.isoformat() for d in as_of_dates),
        "label_timespans": list(label_timespans),
        "problem_type": problem_type,
    }
    derivation = derive(
        kind=LABELS_KIND,
        config=canonical_config,
        parents=[cohort_derivation],
        source_pins=source_pins,
        engine_versions=engine_versions_for(LABELS_KIND),
    )

    hit = cache_hit(db_engine, derivation, policy=policy)
    if hit is not None:
        logger.info(f"Labels {derivation.id[:12]}… already built — reusing (cache hit)")
        record_use(db_engine, run_id, [hit["artifact_id"]])
        return hit["artifact_id"]

    begin_artifact(
        db_engine,
        derivation,
        kind=LABELS_KIND,
        config=canonical_config,
        source_pins=source_pins,
        engine_versions=engine_versions_for(LABELS_KIND),
        run_id=run_id,
        parents=[cohort_artifact_id],
    )
    artifact_id = derivation.id
    try:
        with db_engine.connection() as conn:
            for as_of_date in as_of_dates:
                for label_timespan in label_timespans:
                    rendered = render_label_query(
                        label_query_template, as_of_date, label_timespan
                    )
                    # The rendered user SQL is embedded directly; psycopg3 reads ``%`` as
                    # the parameter marker, so literal ``%`` in the user's query (LIKE
                    # patterns etc.) is doubled to ``%%``. The %(name)s binds in
                    # select_columns stay as-is.
                    # cast: the label query is operator-supplied template SQL —
                    # dynamic by design; LiteralString cannot apply here.
                    sql = cast(
                        LiteralString,
                        f"insert into triage.labels ({target_columns})"
                        + f" select {select_columns} from ({rendered.replace('%', '%%')}) sub"
                        + " on conflict do nothing",
                    )
                    conn.execute(
                        sql,
                        {
                            "label_hash": artifact_id,
                            "as_of_date": as_of_date,
                            "label_timespan": label_timespan,
                        },
                    )
        # Refresh the planner's statistics before anything reads these rows (#102). Until
        # autoanalyze runs, the new label_hash and any new label_timespan look almost
        # absent, and every evaluation query that joins the labels plans for one row.
        # ANALYZE samples a fixed number of rows, so this costs well under a second
        # on a table of tens of millions of rows.
        with db_engine.connection() as conn:
            conn.execute("analyze triage.labels")
        # Fail here, before any matrix or model is built, instead of after the first fit.
        if problem_type == "classification":
            _reject_non_binary_labels(db_engine, artifact_id)
        mark_built(
            db_engine,
            artifact_id,
            output_ref=LABELS_OUTPUT_REF,
            kind=LABELS_KIND,
            run_id=run_id,
        )
    except Exception:
        mark_failed(db_engine, artifact_id, kind=LABELS_KIND, run_id=run_id)
        raise

    record_use(db_engine, run_id, [artifact_id])
    logger.info(
        f"Built labels {artifact_id[:12]}… ({problem_type}) over"
        + f" {len(as_of_dates)} as_of_date(s) × {len(label_timespans)} timespan(s)"
    )
    return artifact_id
