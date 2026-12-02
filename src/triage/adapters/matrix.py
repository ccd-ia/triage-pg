"""Greenfield matrix assembler — the triage-pg ↔ featurizer seam (ADR-0008, ADR-0009, ADR-0015).

This is the most load-bearing adapter: it turns a *featurizer ER-graph config* + a built
*cohort* + built *labels* into a Parquet design matrix registered in the artifact DAG. It is
the home of two ADR boundaries:

* **The featurizer seam (ADR-0008, adapter-spec §2).** featurizer owns the ER-graph + DFS
  and renders a *dense* ``(as_of_date × target-entity)`` feature matrix; triage-pg owns only
  the seam — it materializes the split's ``as_of_dates`` (the runtime table featurizer reads
  by bare name), passes the config through with ``as_of_boundary: exclusive`` (triage's
  strictly-before point-in-time rule), and then applies the cohort + labels as INNER-JOIN
  *selection masks* on ``(entity_id, as_of_date[, label_timespan])``. Triage concepts never
  leak into featurizer.
* **The imputation leakage boundary (ADR-0009, adapter-spec §3).** featurizer emits
  NULL-preserving features + ``__missing`` flags + fit-free zero-fills; the adapter does the
  *fit-based* fills (mean/median/mode/binary_mode), and those statistics are computed over
  the **train split only**, persisted into ``triage.matrices.metadata``, and **reused** for
  the test matrix — never recomputed on the test split. The train→test parent edge in the
  DAG *is* that leakage boundary.

Output path — Arrow/Polars, not one-pass SQL (documented choice)
----------------------------------------------------------------
adapter-spec §2.8/§3.1 *prefer* "SQL → Parquet in one pass over ``Featurizer.query``"; they
also permit Arrow/Polars "if you keep the leakage boundary intact." We assemble in
**pyarrow + Polars**, deliberately:

1. featurizer feature names render as ``COUNT(orders.amount|interval=P30D)`` — parens, pipes
   and dots — which are punishing to round-trip through a wrapped, double-quoted SQL
   subquery; as Arrow/Polars column names they are just strings.
2. Wide configs shard into ``query_groups`` (multiple SQLs that re-join on the keys);
   ``Featurizer.to_arrow`` already re-joins those into one Table, so consuming Arrow avoids
   re-implementing the group merge in SQL.
3. featurizer's *fit-free* pass (:func:`featurizer.imputation.impute_arrow`, the pass
   ``to_arrow(impute=True)`` applies) runs over the matrix's concatenated feature
   slices, which hold featurizer's raw output. It performs the pass for the aggregations it
   classifies as count-like (→ 0), leaves measures NULL, and emits ``<feature>__missing``
   0/1 flags. featurizer's count-like classification is **narrower** than the triage
   imputation policy, though — e.g. recency/tenure *time-since* primitives are left NULL — so
   the adapter applies the policy's *own* fit-free fills (:func:`_apply_fit_free`:
   zero/constant per :class:`ImputationPolicy`) on top, for every feature whose rule is
   fit-free. It does **not** re-spell featurizer's count-like classification in SQL (that
   would duplicate it, against ADR-0008); it only fills the residual the policy declares. The
   adapter then adds the *fit-based* fills (the leakage boundary), and a fail-fast guard
   (:func:`_check_no_nulls_remain`) asserts no NULL survives — so a NaN can never silently
   reach the model (ADR-0009 "imputation required"; trees tolerate NaN and would mask it).

The leakage boundary is preserved identically in Arrow: the fit-based statistic is computed
over the *train Table's rows only*, persisted, and on the test side read back and applied with
``fill_null`` — never recomputed from test rows, never per ``as_of_date``. Fit-free fills need
no statistic, so they are applied identically on train and test (leakage-safe).

Lifecycle (mirrors :mod:`triage.adapters.cohort` / :mod:`~.labels`)
-------------------------------------------------------------------
Three kinds of artifact node take part in a matrix build:

* one ``feature_group`` node per ``as_of_date`` — a stored feature slice
  (:mod:`triage.adapters.feature_slices`). Its identity is the featurizer config, the cohort
  config without its date list, the date, the source pins and
  ``engine_versions_for('feature_group')`` (which adds featurizer). It has no input edge.
  Slices that exist are read; the missing ones are computed in one featurizer call;
* with a ``history_query``, one ``target_history`` node per ``as_of_date`` — a stored
  history slice (:mod:`triage.adapters.history_slices`), identity over the history query, the
  cohort config without its date list, the date and the source pins. No input edge either.
  Missing dates run the query one date at a time;
* a ``matrix`` node — identity over ``{temporal_config.canonical(), featurizer config,
  imputation_policy.canonical(), matrix_kind, label_timespan, as_of_dates, lookback}``,
  parents ``[feature slices…, history slices…, cohort, labels]`` (+ the train matrix for a
  test matrix), ``engine_versions_for('matrix')`` (triage-pg only).
  ``matrices.matrix_uuid = as_uuid(matrix artifact_id)`` (ADR-0015).

The matrix: ``derive`` → reuse when built and its Parquet exists (``record_use`` on hit,
slices included) → resolve history slices and run the target-history gap check → resolve
feature slices → ``begin_artifact`` →
assemble → ``mark_built`` → ``record_use``, with ``mark_failed`` + re-raise on any error.
The written rows are sorted by ``(as_of_date, entity_id)``, so the bytes do not depend on
which slices were reused.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from triage.adapters.imputation import ImputationPolicy, ImputationRule
from triage.adapters.target_history import (
    NO_TARGET_HISTORY,
    TargetHistory,
    build_target_history_lags,
    check_history_gaps,
    is_reserved_history_column,
    pivot_series_to_history_columns,
)
from triage.adapters.history_slices import (
    history_slice_derivation,
    resolve_history_slices,
)
from triage.adapters.feature_slices import (
    FEATURE_GROUP_KIND,
    SliceSet,
    featurizer_identity,
    resolve_slices,
    reusable_output,
    slice_derivation,
)
from triage.adapters.temporal import TemporalConfig

if TYPE_CHECKING:
    from featurizer import Featurizer
from triage.artifacts import (
    begin_artifact,
    get_artifact,
    mark_built,
    mark_failed,
    record_use,
)
from triage.derivation import Derivation, as_uuid, derive, engine_versions_for
from triage.logging import get_logger
from triage.profiles.protocols import StorageAdapter
from triage.profiles.storage import write_parquet
from triage.util.db import DictRowPool

logger = get_logger(__name__)

__all__ = [
    "build_matrix",
    "MatrixResult",
    "MATRIX_KIND",
    "FEATURE_GROUP_KIND",
]

MATRIX_KIND = "matrix"


def _missing_suffix() -> str:
    """featurizer's missing-indicator suffix (adapter-spec §3.3).

    Read from the package so we never drift from the engine's constant; falls back to the
    documented literal if the symbol is ever renamed (a loud-enough place to notice).
    """
    try:
        from featurizer import MISSING_INDICATOR_SUFFIX

        return MISSING_INDICATOR_SUFFIX
    except ImportError:
        return "__missing"


# The leading key columns featurizer's Arrow output carries (adapter-spec §2.3): the
# as_of_date and the target entity's id. These are never features, never imputed.
_AS_OF_COL = "as_of_date"

# How the fitted per-feature statistics are stored under triage.matrices.metadata.
# {"fit_based_stats": {"<feature>": {"stat": "mean", "value": 12.3}, ...}}.
_FIT_STATS_KEY = "fit_based_stats"

# Train-fitted categorical code maps, stored alongside the fit stats (adapter-spec §4):
# {"cat_encodings": {"<feature>": {"<category>": <code int>, ...}, ...}}. Code 0 is reserved
# for unknown (unseen-at-test / NULL). This is the *learned-vocabulary* path — a fit-based
# transform fitted on the train split only and reused for test (ADR-0009 extension).
_CAT_ENC_KEY = "cat_encodings"

# The raw target-history series' gap counts ({n_series, n_series_with_gaps, example}), stored
# so a reused matrix is checked against the grid of the run that reuses it.
_HISTORY_GAPS_KEY = "history_gaps"

# Above this many distinct *train* categories an ordinal-encoded column is almost certainly an
# identifier (or a leakage/overfit risk). We still ordinal-encode it (one column, no width
# blow-up) but warn loudly so it gets a featurizer ``role: identifier``. One-hot is never
# auto-applied by the adapter (that is the declared/fixed-vocabulary path, in featurizer).
_MAX_CAT_CARDINALITY = 100


@dataclass(frozen=True)
class MatrixResult:
    """What :func:`build_matrix` returns: the matrix node plus its companion ids."""

    matrix_artifact_id: str
    # one feature slice per as_of_date of the matrix, in date order
    feature_slice_artifact_ids: tuple[str, ...]
    storage_uri: str
    num_entities: int
    num_features: int
    feature_names: list[str]
    fit_based_stats: dict[str, dict[str, Any]]
    cache_hit: bool
    # train-fitted categorical code maps (adapter-spec §4); default-empty so existing
    # constructors are unaffected. {feature: {category: code}}, code 0 = unknown.
    cat_encodings: dict[str, dict[str, int]] = field(default_factory=dict)
    # the raw target-history series' gap counts (PivotResult.summary()); empty without one.
    history_gaps: dict[str, Any] = field(default_factory=dict)
    # one history slice per as_of_date, in date order; empty without a history_query.
    history_slice_artifact_ids: tuple[str, ...] = ()


def _reconstruct_derivation(
    engine: DictRowPool, artifact_id: str, what: str
) -> Derivation:
    """Re-read an upstream artifact and rebuild just enough of its Derivation to chain.

    Parents enter a child's hash by their ``id`` (strict) and ``logical_id`` (fallback);
    we reconstruct both from the stored row. Mirrors the cohort-parent reconstruction in
    :mod:`triage.adapters.labels`.
    """
    row = get_artifact(engine, artifact_id)
    if row is None:
        raise ValueError(
            f"{what} artifact {artifact_id!r} does not exist — build it before the"
            + " matrix (the matrix->parent edge requires the parent row)"
        )
    return Derivation(
        id=row["artifact_id"],
        logical_id=row["logical_id"],
        cacheable=row["cacheable"],
    )


#: The column of the runtime ``as_of_dates`` table that holds the cohort's entity id, named
#: to featurizer as ``as_of_dates.id_column`` (a paired cohort, featurizer 1.3.0+).
_COHORT_ID_COL = "triage_cohort_id"


def _featurizer_config_yaml(
    featurizer_config: Mapping[str, Any], *, paired: bool = False
) -> str:
    """Render the featurizer config with ``as_of_boundary: exclusive`` forced on.

    triage-pg requires data knowable *strictly before* ``as_of_date`` (CLAUDE.md cardinal
    rule); featurizer's default boundary is ``inclusive`` (``<=``). We override it here so
    every triage-pg featurizer run cuts on ``<`` — the smoke-tested
    ``where <ts> < aod.as_of_date`` / ``daterange(..., '[)')`` shape. A caller that sets a
    different boundary is overridden with a warning (the strict rule is not negotiable).

    ``as_of_dates`` belongs to the adapter too, because the adapter writes that table.
    ``paired=True`` declares its cohort-id column so featurizer computes only the cohort's
    ``(as_of_date, entity)`` pairs (#8). It is added here, at render time, and never to the
    config that feature_group identity hashes, so pairing moves no hash.
    """
    cfg = dict(featurizer_config)
    requested = cfg.get("as_of_boundary")
    if requested not in (None, "exclusive"):
        logger.warning(
            f"featurizer_config requested as_of_boundary={requested!r}; triage-pg forces"
            + " 'exclusive' (strictly-before point-in-time correctness, ADR-0008/§2.4)"
        )
    cfg["as_of_boundary"] = "exclusive"
    if cfg.pop("as_of_dates", None) is not None:
        logger.warning(
            "featurizer_config declares as_of_dates; triage-pg ignores it — the adapter"
            + " writes that table from the cohort and pairs each date with its entities"
        )
    if paired:
        cfg["as_of_dates"] = {"id_column": _COHORT_ID_COL}
    return yaml.safe_dump(cfg, sort_keys=True)


def feature_labels(featurizer_config: Mapping[str, Any]) -> dict[str, str]:
    """Map each output column name → its full, untruncated featurizer label.

    A generated feature name longer than PostgreSQL's 63-byte identifier cap is
    hash-truncated *from the tail* (``…interval=P~67a3dcf5``), so the physical column is a
    lossy view of what the feature actually is. featurizer's manifest carries the label —
    the only lossless surface — which is what ``feature_groups.definitions`` globs are
    matched against (ADR-0023).

    Built from the **config alone, with no database connection**: featurizer's planner runs
    inside ``Featurizer.__init__``, and triage-pg always declares one-hot vocabularies
    (adapter-spec §4 fixed-vocabulary path), so the manifest is fully determined without
    touching PG.

    That property is load-bearing, not incidental. ``_run_featurizer`` executes only on a
    cache MISS; a matrix cache hit returns early with ``feature_names`` read off the
    artifact row. Deriving labels from the config means the map is identical cold or warm,
    so feature-group partitioning cannot depend on cache state — a config that groups one
    way on a fresh database and another way on a re-run would be a worse defect than the
    truncation it fixes.
    """
    with _featurizer_from(featurizer_config) as featurizer:
        return {entry.column: entry.label for entry in featurizer.feature_manifest}


@contextmanager
def _featurizer_from(
    featurizer_config: Mapping[str, Any], *, paired: bool = False
) -> Iterator[Featurizer]:
    """A validated ``Featurizer`` for ``featurizer_config``, its YAML file kept until exit.

    featurizer takes a config path, so the rendered YAML goes to a temporary file that is
    removed when the block ends.
    """
    from featurizer import Featurizer

    with tempfile.NamedTemporaryFile(
        "w", suffix=".yaml", delete=False, encoding="utf-8"
    ) as handle:
        handle.write(_featurizer_config_yaml(featurizer_config, paired=paired))
        config_path = handle.name
    try:
        yield Featurizer(config_path, validate=True)
    finally:
        Path(config_path).unlink(missing_ok=True)


def _target_id_column(featurizer_config: Mapping[str, Any]) -> str:
    """The target entity's id column, from the config alone (no database).

    featurizer's planner runs in ``Featurizer.__init__``, so the target is known without a
    connection. The feature-slice path needs it when every slice hits and featurizer never
    runs.
    """
    with _featurizer_from(featurizer_config) as featurizer:
        target = featurizer.target
    assert target.id is not None  # validate=True guarantees a target id
    return target.id.name


def _run_featurizer(
    db_engine: DictRowPool,
    featurizer_config: Mapping[str, Any],
    as_of_dates: Sequence[date],
    cohort_artifact_id: str,
    *,
    impute: bool = True,
):
    """Run featurizer over the split's cohort pairs; return (pyarrow.Table, target_id_col).

    Materializes ``as_of_dates`` as the cohort's ``(as_of_date, entity)`` pairs on this
    build's dates and runs ``Featurizer.to_arrow(impute=impute)`` on the *same* psycopg
    connection (the table is connection-visible). With ``impute=True`` featurizer applies
    its fit-free pass (zero-fill count-likes, NULL-preserve measures, ``__missing`` flags);
    the feature-slice path passes ``False`` and runs that pass later, over the matrix's
    concatenated slices. The keys ``(as_of_date, <target id>)`` are left untouched.
    """
    with _featurizer_from(featurizer_config, paired=True) as featurizer:
        assert featurizer.target.id is not None  # validate=True guarantees a target id
        target_id_col = featurizer.target.id.name

        # featurizer reads ``as_of_dates`` (and the source tables) by bare name on this
        # connection (ADR-0019: a pooled psycopg3 connection passed straight through — no
        # raw_connection unwrap). The as_of_dates table is created + committed before
        # to_arrow so featurizer's own queries see it on the same connection.
        with db_engine.connection() as conn:
            with conn.cursor() as cur:
                _materialize_as_of_dates_psycopg(cur, as_of_dates, cohort_artifact_id)
            conn.commit()
            table = featurizer.to_arrow(connection=conn, impute=impute)
            if not hasattr(table, "column_names"):  # an OrderedDict of column groups
                table = _merge_arrow_groups(table, target_id_col)
        table = _drop_carried_keys(table, featurizer)
    return table, target_id_col


def _carried_key_columns(featurizer) -> list[str]:
    """The target's identifier columns, other than its id, that are not features.

    featurizer projects every identifier column of the target next to its id: the temporal
    and spatial indexes, the keys of the relationships the target is a parent of, and its
    ``index``-typed variables (``Entity.identifier_columns``). Its feature manifest leaves
    them out, but the output table carries them, and triage-pg used to read every non-key
    column as a feature (#50): a surrogate key went into the design matrix as a number. A
    column the user also declares as a variable is in the manifest, so it stays a feature.
    """
    target = featurizer.target
    features = {entry.column for entry in featurizer.feature_manifest}
    return [
        name
        for name in target.identifier_columns()
        if name != target.id.name and name not in features
    ]


def _drop_carried_keys(table, featurizer):
    """``table`` without :func:`_carried_key_columns`, so it holds the keys and the features."""
    carried = [c for c in _carried_key_columns(featurizer) if c in table.column_names]
    if not carried:
        return table
    logger.info(f"Dropping the target's identifier columns {carried}: not features")
    return table.drop_columns(carried)


def _materialize_as_of_dates_psycopg(
    cur, as_of_dates: Sequence[date], cohort_artifact_id: str
) -> None:
    """(Re)create the runtime ``as_of_dates`` table featurizer reads by bare name.

    adapter-spec §2.3: featurizer's rendered SQL is
    ``select aod.as_of_date, t.* from as_of_dates as aod cross join lateral (...)`` — it
    expects a table ``as_of_dates`` resolvable on the connection's search_path. The adapter
    owns this table; we drop+recreate it for the split's dates so one matrix build sees
    exactly its own as_of_dates and nothing leaks between builds on a shared db.

    It holds the cohort's ``(as_of_date, entity_id)`` pairs, restricted to this build's
    dates, in the column the rendered config names (``as_of_dates.id_column``). featurizer
    then computes only those pairs instead of every target row under every date: the dense
    product kept about one row in a few thousand on a date-defined cohort (#8). The date
    filter is not optional: the cohort artifact spans every split's dates.

    It is a **TEMP** table (``pg_temp``, first on the search_path so featurizer resolves it):
    session-scoped, auto-dropped, invisible to other connections — never pollutes ``public``
    and cannot collide/race with a concurrent build on another connection (DB-audit #1).
    featurizer reads it on this *same* connection, so visibility is guaranteed. The drop
    names ``pg_temp``: unqualified, on a connection with no temp table yet, it would resolve
    to a permanent ``public.as_of_dates``.
    """
    cur.execute("drop table if exists pg_temp.as_of_dates")
    cur.execute(
        "create temp table as_of_dates as"
        + f" select distinct as_of_date, entity_id as {_COHORT_ID_COL}"
        + " from triage.cohorts"
        + " where cohort_hash = %(h)s and as_of_date = any(%(dates)s)",
        {"h": cohort_artifact_id, "dates": list(as_of_dates)},
    )


def _materialize_pairs(cur, pairs: Sequence[tuple[date, int]]) -> None:
    """(Re)create the same ``pg_temp.as_of_dates`` from explicit ``(as_of_date, entity_id)`` pairs.

    The cohort-hash variant above reads the pairs from ``triage.cohorts``. This one takes them
    from the caller, for a run that has no cohort artifact: the leakage check
    (:mod:`triage.diagnostics.leakage`). The table has the same name, columns and temp scope,
    so featurizer reads it the same way. It commits nothing; the caller owns the transaction.
    """
    cur.execute("drop table if exists pg_temp.as_of_dates")
    cur.execute(
        "create temp table as_of_dates as"
        + f" select distinct p.as_of_date, p.entity_id as {_COHORT_ID_COL}"
        + " from unnest(cast(%(dates)s as date[]), cast(%(ids)s as bigint[]))"
        + " as p (as_of_date, entity_id)",
        {
            "dates": [as_of_date for as_of_date, _ in pairs],
            "ids": [entity_id for _, entity_id in pairs],
        },
    )


def _merge_arrow_groups(groups, target_id_col: str):
    """Re-join column-group Tables (wide-config sharding) on the (as_of_date, id) keys.

    Every group carries the target's full identifier columns, not only its id: the keys of
    the relationships the target is a parent of travel with it (featurizer's
    ``Entity.identifier_columns``). The groups still re-join on ``(as_of_date, id)`` alone,
    so a later group's copy of a column the merged frame already holds is dropped before
    the join. Left in, polars names it ``<column>_right`` on the second group and refuses
    the same name on the third. The merged frame is the table a single query would return:
    each carried column once, from the first group.
    """
    import polars as pl

    keys = [_AS_OF_COL, target_id_col]
    merged: pl.DataFrame | None = None
    for table in groups.values():
        frame = pl.from_arrow(table)
        assert isinstance(frame, pl.DataFrame)  # from_arrow(Table) is a frame
        if merged is None:
            merged = frame
            continue
        held = set(merged.columns) - set(keys)
        carried = [column for column in frame.columns if column in held]
        merged = merged.join(frame.drop(carried), on=keys, how="left")
    assert merged is not None, "sharding always yields at least one column group"
    return merged.to_arrow()


def _target_temporal_ix(featurizer_config: Mapping[str, Any] | None) -> str | None:
    """The target entity's own ``temporal_ix`` column name, if the config names one.

    featurizer passes it through as a Date-typed *feature* column even though it is not in the
    entity's ``variables:`` map. The leak guard used to drop it with the advice "mark it
    role:identifier in the featurizer config", which cannot be followed — there is no variable
    to mark (#12). Excluding it by name here removes it at the only place that knows it is the
    target's clock rather than a feature.
    """
    if not featurizer_config:
        return None
    target = featurizer_config.get("target")
    for entity in featurizer_config.get("entities", []) or []:
        if entity.get("alias") == target:
            ix = entity.get("temporal_ix")
            return str(ix) if ix else None
    return None


def _cohort_rows_without_features(cohort, features, as_of_dates: Sequence[date]):
    """The cohort rows on this build's ``as_of_dates`` that featurizer emitted no row for.

    The features ⋈ cohort inner join drops them. The known cause is featurizer's ADR-0017
    (since 1.3.0): a target that declares a ``temporal_ix`` emits no row dated on or after the
    as-of date — triage-pg forces the ``exclusive`` boundary — so a cohort member whose own
    clock is not yet knowable leaves the matrix. ``_load_cohort`` returns every date of the
    cohort artifact, so the check is restricted to the dates this matrix was built for.
    """
    import polars as pl

    in_build = cohort.filter(pl.col(_AS_OF_COL).is_in(list(as_of_dates)))
    return in_build.join(
        features.select("entity_id", _AS_OF_COL),
        on=["entity_id", _AS_OF_COL],
        how="anti",
    )


def _unmatched_cohort_message(
    unmatched, matrix_kind: str, target_temporal_ix: str | None
) -> str:
    """The warning for cohort rows the features ⋈ cohort join dropped (see above)."""
    sample = ", ".join(
        f"({row['entity_id']}, {row[_AS_OF_COL]})"
        for row in unmatched.head(3).iter_rows(named=True)
    )
    if target_temporal_ix:
        cause = (
            f"the target declares temporal_ix={target_temporal_ix!r}, and featurizer (1.3.0+,"
            + f" its ADR-0017) emits no target row whose {target_temporal_ix} is on or after"
            + " the as_of_date. Remove the target's temporal_ix to keep every cohort row, or"
            + " restrict the cohort query to entities already known on the date."
        )
    else:
        cause = "the cohort names entity ids the featurizer target table does not hold."
    return (
        f"{unmatched.height} cohort row(s) of the {matrix_kind} matrix have no feature row and"
        + f" are dropped (e.g. {sample}): {cause}"
    )


def _feature_columns(
    column_names: Sequence[str],
    target_id_col: str,
    target_temporal_ix: str | None = None,
) -> list[str]:
    """Feature columns = everything that is neither a key, a ``__missing`` flag, the target
    entity's own ``temporal_ix``, nor a reserved ``_target_lag_*`` column.

    The target-history lags (ADR-0030) are joined into the matrix for the time-series baselines
    ONLY; excluding the reserved prefix here keeps them out of the feature set — so no real model
    trains on the label's own lags, and the fit-based/fit-free imputation passes (which run over
    the feature columns) never touch the structurally-missing history (ADR-0009).

    ``target_temporal_ix`` is the target entity's clock (``signup_date``, ``knowledge_date``…),
    which featurizer emits as a feature but which no user can declare ``role: identifier``
    because it is not a declared variable (#12).
    """
    keys = {_AS_OF_COL, target_id_col}
    if target_temporal_ix:
        keys.add(target_temporal_ix)
    suffix = _missing_suffix()
    return [
        name
        for name in column_names
        if name not in keys
        and not name.endswith(suffix)
        and not is_reserved_history_column(name)
    ]


def _missing_flag_columns(
    feature_columns: Sequence[str], policy: ImputationPolicy
) -> list[str]:
    """The ``__missing`` flag columns this matrix trains on, one per flagged feature (#117).

    Decided by the imputation policy, never by the data: featurizer writes a flag only where a
    column had NULLs in *this* matrix's rows, so a data-driven list would differ between splits
    and between train and test — and the feature list enters the model-group hash.
    """
    suffix = _missing_suffix()
    return [
        f"{feature}{suffix}"
        for feature in feature_columns
        if policy.resolve(_metric_of(feature)).flags_missing
    ]


def _align_missing_flags(frame, flag_columns: Sequence[str]):
    """Keep exactly ``flag_columns`` among the frame's ``__missing`` columns. Polars in/out.

    A flag featurizer did not write (the feature had no NULL in these rows) is added as 0; a
    flag no rule asks for (``zero_noflag``, ``null_category``, ``error``, or a dropped feature)
    is removed, so it is not written to the Parquet either.
    """
    import polars as pl

    suffix = _missing_suffix()
    wanted = set(flag_columns)
    unwanted = [c for c in frame.columns if c.endswith(suffix) and c not in wanted]
    absent = [c for c in flag_columns if c not in frame.columns]
    frame = frame.drop(unwanted)
    if absent:
        frame = frame.with_columns([pl.lit(0, dtype=pl.Int64).alias(c) for c in absent])
    return frame


def _numeric_dtypes():
    """The Polars numeric dtype tuple (sklearn consumes a numeric design matrix).

    Lazy import so polars stays an assembly-time dependency. Shared by the fit-free fill and the
    non-numeric leak guard so the two never drift.
    """
    import polars as pl

    return (
        pl.Int8, pl.Int16, pl.Int32, pl.Int64,
        pl.UInt8, pl.UInt16, pl.UInt32, pl.UInt64,
        pl.Float32, pl.Float64,
    )  # fmt: skip


def _cast_boolean_features(frame, feature_columns: Sequence[str]):
    """Cast Boolean feature columns to ``Int8`` so the leak guard keeps them (#12).

    A PostgreSQL ``boolean`` is already a 0/1 feature: numpy casts it for free and every
    estimator in the grid handles it. It is not like the other non-numeric types, which need a
    user decision — so dropping it lost a column the config explicitly declared, and the run
    trained on a matrix narrower than the one ``analyze-config`` had counted.

    The cast happens HERE rather than by widening :func:`_numeric_dtypes`, which is deliberately
    shared with the fit-free fill "so the two never drift": teaching that tuple about Boolean
    would also change which columns the imputation passes touch, as a side effect of a fix about
    the design matrix. After this cast there is no Boolean left for either to disagree about.

    Returns ``(frame, cast_names)``.
    """
    import polars as pl

    to_cast = [c for c in feature_columns if frame.schema.get(c) == pl.Boolean]
    if not to_cast:
        return frame, []
    frame = frame.with_columns([pl.col(c).cast(pl.Int8) for c in to_cast])
    logger.info(
        "cast %d boolean feature column(s) to 0/1 — %s",
        len(to_cast),
        to_cast,
    )
    return frame, to_cast


def _numeric_feature_columns(frame, feature_columns: Sequence[str]) -> list[str]:
    """Drop any feature column that is not numeric *after* categorical encoding (leak guard).

    A non-numeric column reaching ``estimator.fit`` would crash it —
    :func:`triage.adapters.model._design_X` does ``frame.select(feature_names).to_numpy()`` with
    no dtype filter. By the time this runs, :func:`_apply_cat_encoding` has turned every direct
    categorical into an ordinal ``Int32`` and :func:`_cast_boolean_features` has turned every
    boolean into ``Int8``, so what is left genuinely needs a user decision.

    The target entity's ``temporal_ix`` no longer arrives here: :func:`_feature_columns` excludes
    it by name, because the old advice to mark it ``role: identifier`` could not be followed (it
    is not a declared variable, #12).
    """
    numeric = _numeric_dtypes()
    kept, dropped = [], []
    for feature in feature_columns:
        (kept if frame.schema.get(feature) in numeric else dropped).append(feature)
    if dropped:
        logger.warning(
            "dropping %d non-numeric feature column(s) from the matrix — %s. sklearn needs a"
            " numeric design matrix. Booleans are cast to 0/1 and direct categoricals are"
            " ordinal-encoded before this point, so each column here is a declared variable"
            " whose type needs a decision: give it role:identifier to drop it at the source,"
            " or role:categorical with a vocabulary to one-hot encode it.",
            len(dropped),
            [(f, str(frame.schema.get(f))) for f in dropped],
        )
    return kept


def _metric_of(feature_name: str) -> str:
    """Map a featurizer feature name to its imputation *metric* key.

    Feature names render as ``AGG(entity.col|interval=W)``; the metric is the leading
    aggregation token lower-cased (``count``, ``sum``, ``mean``, …) — the same key space the
    inherited ``aggregates_imputation`` block uses (adapter-spec §3.2). A name without a
    parenthesized agg (a passed-through direct variable) maps to ``all`` via the policy's
    fallback, so we return the name itself and let :meth:`ImputationPolicy.resolve` fall back.
    """
    head, _, _ = feature_name.partition("(")
    token = head.strip().lower()
    return token or feature_name


def _fit_statistic(frame, feature: str, rule: ImputationRule) -> float | None:
    """Compute a fit-based statistic for ``feature`` over the given (train) rows only.

    Returns ``None`` when the column is entirely null (no basis to fit) — the COALESCE then
    leaves the value null, which a downstream ``error`` rule would catch. mean/median/mode
    map to the obvious Polars reductions; ``binary_mode`` is ``mean(col) > 0.5`` rendered as
    1.0/0.0 (adapter-spec §3.2).
    """
    import polars as pl

    col = frame.get_column(feature).drop_nulls()
    if col.len() == 0:
        return None
    if rule.type == "mean":
        return float(col.mean())
    if rule.type == "median":
        return float(col.median())
    if rule.type == "mode":
        modes = col.mode()
        if modes.len() == 0:
            return None
        # deterministic tie-break: smallest modal value
        return float(modes.sort()[0])
    if rule.type == "binary_mode":
        return 1.0 if float(col.mean()) > 0.5 else 0.0
    raise ValueError(f"_fit_statistic called for non-fit-based rule {rule.type!r}")


def _apply_fit_based(
    frame,
    feature_columns: Sequence[str],
    fitted: Mapping[str, dict[str, Any]],
):
    """COALESCE each fit-based feature with its (train-fitted) statistic. Polars in/out.

    ``fitted`` is the persisted ``{feature: {"stat": ..., "value": ...}}`` map — for the
    train matrix it was just computed over these rows; for the test matrix it was read from
    the train matrix's metadata. Either way the *value* is the single source of truth here:
    we never recompute from ``frame`` (that would be the ADR-0009 leak on the test side).
    """
    import polars as pl

    exprs = []
    for feature in feature_columns:
        stat = fitted.get(feature)
        if stat is None or stat.get("value") is None:
            continue
        exprs.append(pl.col(feature).fill_null(stat["value"]).alias(feature))
    return frame.with_columns(exprs) if exprs else frame


def _apply_fit_free(
    frame,
    feature_columns: Sequence[str],
    policy: ImputationPolicy,
):
    """Fill every *fit-free* feature's NULLs per the policy (zero/constant). Polars in/out.

    featurizer's ``impute=True`` only zero-fills the aggregations it classifies as count-like;
    measures and recency/tenure *time-since* primitives are left NULL. This pass closes that
    gap for every feature whose resolved rule is fit-free, so the triage ``ImputationPolicy``
    (not featurizer's narrower heuristic) is authoritative for fit-free fills. Fit-free fills
    need no fitted statistic, so they are leakage-safe and applied identically on train and
    test (ADR-0009, adapter-spec §3). Fit-based and ``error`` features are left untouched here
    (handled by :func:`_apply_fit_based` / caught by :func:`_check_no_nulls_remain`).
    """
    import polars as pl

    numeric = (
        pl.Int8, pl.Int16, pl.Int32, pl.Int64,
        pl.UInt8, pl.UInt16, pl.UInt32, pl.UInt64,
        pl.Float32, pl.Float64,
    )  # fmt: skip
    exprs = []
    for feature in feature_columns:
        rule = policy.resolve(_metric_of(feature))
        if rule.kind != "fit_free":
            continue
        if rule.type in ("zero", "zero_noflag"):
            fill: Any = 0
        elif rule.type == "constant":
            fill = rule.value
        else:
            # null_category (categoricals) is already handled by _apply_cat_encoding's
            # fill_null(0); nothing to fill here for a non-categorical column.
            continue
        if frame.schema[feature] not in numeric:
            # A zero/constant fill is only meaningful for a numeric feature. A non-numeric
            # column here (e.g. a target temporal_ix date that leaked into the feature set)
            # is left for _check_no_nulls_remain to flag if it actually carries NULLs, rather
            # than crashing fill_null on an incompatible dtype.
            continue
        exprs.append(pl.col(feature).fill_null(fill).alias(feature))
    return frame.with_columns(exprs) if exprs else frame


def _categorical_features(frame, feature_columns: Sequence[str]) -> list[str]:
    """Feature columns whose dtype is string/categorical — these need encoding before sklearn.

    featurizer aggregates child-event categoricals to numbers already; what reaches here as a
    string is a *direct* target-entity categorical (e.g. ``facility_type``) that would crash
    ``estimator.fit`` on the raw value (adapter-spec §4).
    """
    import polars as pl

    string_types = (pl.Utf8, pl.String, pl.Categorical)
    return [f for f in feature_columns if frame.schema.get(f) in string_types]


def _fit_cat_encoding(train_frame, feature: str) -> dict[str, int]:
    """Train-only ``{category: code}`` map for one categorical feature (adapter-spec §4).

    Categories present in the *train* rows only, ``drop_nulls().unique().sort()`` →
    deterministic codes starting at 1 (**code 0 is reserved** for unknown: unseen-at-test and
    NULL). This is the "fit" — computed on train, persisted, reused for test, never refit.
    """
    cats = train_frame.get_column(feature).drop_nulls().unique().sort().to_list()
    if len(cats) > _MAX_CAT_CARDINALITY:
        logger.warning(
            f"categorical feature {feature!r} has {len(cats)} distinct train values"
            + f" (> {_MAX_CAT_CARDINALITY}) — likely an identifier; ordinal-encoding it"
            + " anyway, but consider marking it role:identifier in the featurizer config"
        )
    return {str(cat): code for code, cat in enumerate(cats, start=1)}


def _apply_cat_encoding(frame, encodings: Mapping[str, Mapping[str, int]]):
    """Replace each encoded string column with its ordinal code (unseen/NULL → 0). Polars in/out.

    ``encodings`` is the persisted ``{feature: {category: code}}`` map — for the train matrix
    just fitted over these rows, for the test matrix read from the train matrix's metadata.
    Either way the *map* is the single source of truth: a test-only category maps to 0, never
    refit (the same ADR-0009 leakage boundary the fit-based stats use).
    """
    import polars as pl

    exprs = []
    for feature, mapping in encodings.items():
        if feature not in frame.columns:
            continue
        exprs.append(
            pl.col(feature)
            .cast(pl.Utf8)
            .replace_strict(dict(mapping), default=0, return_dtype=pl.Int32)
            .fill_null(0)
            .alias(feature)
        )
    return frame.with_columns(exprs) if exprs else frame


def _resolve_cat_encodings(
    db_engine: DictRowPool,
    design,
    feature_columns: Sequence[str],
    train_matrix_artifact_id: str | None,
) -> dict[str, dict[str, int]]:
    """The categorical code maps for this matrix — the leakage boundary, mirroring fit stats.

    * **Train matrix**: fit a code map per categorical (string) feature over *these* rows.
    * **Test matrix**: read the train matrix's persisted maps from ``triage.matrices.metadata``
      and reuse them — never refit (refitting on test categories is the ADR-0009 leak).
    """
    if train_matrix_artifact_id is not None:
        train_meta = _existing_matrix_row(db_engine, train_matrix_artifact_id)
        encodings = (train_meta["metadata"] or {}).get(_CAT_ENC_KEY, {})
        if encodings:
            logger.info(
                f"Test matrix reusing {len(encodings)} train-fitted categorical encoding(s)"
                + " (no refit on test — ADR-0009 leakage boundary)"
            )
        return dict(encodings)

    cat_features = _categorical_features(design, feature_columns)
    encodings = {f: _fit_cat_encoding(design, f) for f in cat_features}
    if encodings:
        logger.info(
            f"Train matrix fitted {len(encodings)} categorical encoding(s):"
            + f" {sorted(encodings)}"
        )
    return encodings


def _check_no_nulls_remain(
    frame, feature_columns: Sequence[str], policy: ImputationPolicy
) -> None:
    """Fail loudly if ANY feature still has a NULL after imputation (ADR-0009, adapter-spec §3.2).

    Every feature must be fully imputed before it reaches a model — a surviving NULL becomes a
    NaN in the Parquet that some estimators (GradientBoosting, LogisticRegression) reject while
    tree ensembles silently tolerate, *masking* the gap. We refuse to ship either. A NULL here
    means one of: an ``error``-ruled feature whose data is genuinely missing; a fit-based
    feature whose statistic was un-computable (all-null on the train split); or a fit-free gap
    (which :func:`_apply_fit_free` should have closed). The message names each offender + rule.
    """
    offenders = [
        f"{feature} (rule {policy.resolve(_metric_of(feature)).type!r})"
        for feature in feature_columns
        if frame.get_column(feature).null_count() > 0
    ]
    if offenders:
        raise ValueError(
            "imputation incomplete — NULLs remain in feature(s) after the fit-free + "
            f"fit-based passes: {offenders!r}. Every feature must be imputable (ADR-0009 "
            "'imputation required'); a fit-based statistic may be un-computable (feature "
            "all-null on the train split) or an 'error' rule's data is missing."
        )


def build_matrix(
    db_engine: DictRowPool,
    run_id: str,
    featurizer_config: Mapping[str, Any],
    cohort_artifact_id: str,
    labels_artifact_id: str,
    temporal_config: TemporalConfig,
    imputation_policy: ImputationPolicy,
    matrix_kind: str,
    as_of_dates: Sequence[date],
    label_timespan: str,
    storage: StorageAdapter,
    storage_root: str,
    lookback: str | None = None,
    train_matrix_artifact_id: str | None = None,
    source_pins: Mapping[str, str | None] | None = None,
    policy: str = "exact",
    target_history: TargetHistory = NO_TARGET_HISTORY,
    missing_label_fill: int | None = None,
) -> MatrixResult:
    """Assemble (or reuse) a Parquet design matrix and register it in the artifact DAG.

    The seam (ADR-0008) and the imputation leakage boundary (ADR-0009): featurizer renders a
    dense feature matrix over ``as_of_dates`` with the *exclusive* point-in-time boundary;
    the cohort + labels select it down by inner join; fit-based imputation statistics are
    fitted on the *train* matrix only and reused for *test*.

    Args:
        db_engine: project-database engine (greenfield ``triage.*`` schema).
        run_id: the owning run; must already exist (FK).
        featurizer_config: the featurizer ER-graph config (dict). ``as_of_boundary`` is
            forced to ``exclusive``.
        cohort_artifact_id: the built cohort (selection mask + feature-group/matrix parent).
        labels_artifact_id: the built labels (the matrix's target join).
        temporal_config: validated :class:`TemporalConfig`; its ``canonical()`` enters the
            matrix node's identity.
        imputation_policy: :class:`ImputationPolicy`; ``canonical()`` enters identity, and
            its fit-based rules drive the train-only statistics.
        matrix_kind: ``'train'`` | ``'test'`` (a :class:`triage.split_kind`).
        as_of_dates: the split's ``as_of_times`` (from timechop via ``temporal_config``).
        label_timespan: the split's label horizon (e.g. ``'6 months'``); joins labels and is
            written to ``matrices.label_timespan``.
        storage: the :class:`~triage.profiles.protocols.StorageAdapter` the Parquet matrix is
            written/read through (local FS or S3).
        storage_root: the artifact root URI; the matrix lands at
            ``<storage_root>/<uuid>.parquet``.
        lookback: optional ``max_training_history`` for train matrices (``matrices.lookback``).
        train_matrix_artifact_id: ``None`` for a train matrix; the train matrix's artifact_id
            for a test matrix — the leakage-boundary parent that carries the fitted stats.
        source_pins: declared-source → version pins (volatile if unpinned, ADR-0014).
        policy: cache lookup policy ('exact' default).
        target_history: the resolved target-history knobs (ADR-0030) — the reserved lag and
            calendar-placed series columns to attach, and the strict gap check.
        missing_label_fill: ``label_config.include_missing_labels_in_train_as`` resolved to
            ``0``/``1`` (#21): the ``outcome`` written for a cohort row with no label. Train
            matrices only. ``None`` keeps the NULL, and the fit drops the row.

    Returns:
        A :class:`MatrixResult` (the matrix + feature-group ids, storage uri, shape, the
        fitted stats, and whether this was a cache hit).
    """
    if matrix_kind not in ("train", "test", "validation", "production"):
        raise ValueError(
            f"matrix_kind {matrix_kind!r} is not a triage.split_kind"
            + " ('train'|'test'|'validation'|'production')"
        )
    if matrix_kind in ("test", "production") and train_matrix_artifact_id is None:
        raise ValueError(
            f"a {matrix_kind} matrix requires train_matrix_artifact_id — the train-fitted"
            + " imputation statistics flow along that parent edge, so test/production reuse"
            + " the train fit rather than refitting (ADR-0009, adapter-spec §3.6)"
        )
    if matrix_kind == "train" and train_matrix_artifact_id is not None:
        raise ValueError("a train matrix must not take a train_matrix parent")
    if missing_label_fill is not None and matrix_kind != "train":
        raise ValueError(
            f"missing_label_fill applies to train matrices only, not {matrix_kind!r} — a"
            + " filled test label would count an unlabeled row as a negative (#21)"
        )
    if not as_of_dates:
        raise ValueError("build_matrix requires at least one as_of_date")

    cohort_deriv = _reconstruct_derivation(db_engine, cohort_artifact_id, "cohort")
    labels_deriv = _reconstruct_derivation(db_engine, labels_artifact_id, "labels")
    cohort_row = get_artifact(db_engine, cohort_artifact_id)
    assert cohort_row is not None  # _reconstruct_derivation raised otherwise
    cohort_config = dict(cohort_row["config"] or {})

    # ---- feature slices: one per as_of_date, grid-independent (see feature_slices). They
    # are derived once here and passed to resolve_slices, so the matrix's parent ids and the
    # slices it reads cannot disagree.
    slice_derivs = {
        d: slice_derivation(featurizer_config, cohort_config, d, source_pins)
        for d in sorted(set(as_of_dates))
    }
    slice_ids = tuple(deriv.id for deriv in slice_derivs.values())
    # ---- history slices: the target-history series, one per as_of_date, with the same
    # grid-independent identity (see history_slices). None without a history_query, so such
    # a matrix keeps exactly the parents and the id it had before history slices existed.
    history_derivs = (
        {
            d: history_slice_derivation(
                target_history.history_query, cohort_config, d, source_pins
            )
            for d in sorted(set(as_of_dates))
        }
        if target_history.history_query
        else {}
    )
    history_ids = tuple(deriv.id for deriv in history_derivs.values())

    # ---- matrix node: temporal + featurizer config + imputation policy + kind + timespan
    # + this matrix's own as_of_dates + lookback. The split's as_of_dates and lookback
    # determine the matrix's rows (each split inner-joins its OWN dates against the shared
    # cohort/labels), so two splits sharing one global temporal_config still produce
    # distinct matrices — they must hash to distinct artifact ids, else a later split's
    # matrix would cache-hit an earlier split's content (a different row set). Note this
    # is the matrix's *own* date slice entering its *own* identity — unlike the cohort and
    # labels, which deliberately span ALL split dates and never fold per-split dates in.
    # The "feature_group" key stays: lineage rebuilds the featurizer config from it.
    matrix_config: dict[str, Any] = {
        "temporal_config": temporal_config.canonical(),
        "feature_group": featurizer_identity(featurizer_config),
        "imputation_policy": imputation_policy.canonical(),
        "matrix_kind": matrix_kind,
        "label_timespan": label_timespan,
        "as_of_dates": sorted(d.isoformat() for d in as_of_dates),
        "lookback": lookback,
    }
    # Target-history (ADR-0030) enters identity: attaching reserved lag/series columns changes
    # the Parquet, so a matrix with them must hash distinctly from one without. The layout
    # keys enter only with history, so a matrix without it hashes exactly as it did before.
    matrix_config.update(target_history.identity())
    # The train-label fill (#21) changes the Parquet's outcome column, so it is identity — but
    # only when set: a matrix built without it hashes exactly as it did before the key existed.
    if missing_label_fill is not None:
        matrix_config["missing_label_fill"] = missing_label_fill
    matrix_parent_derivs = [
        *slice_derivs.values(),
        *history_derivs.values(),
        cohort_deriv,
        labels_deriv,
    ]
    if train_matrix_artifact_id is not None:
        matrix_parent_derivs.append(
            _reconstruct_derivation(db_engine, train_matrix_artifact_id, "train matrix")
        )
    matrix_derivation = derive(
        kind=MATRIX_KIND,
        config=matrix_config,
        parents=matrix_parent_derivs,
        source_pins=source_pins,
        engine_versions=engine_versions_for(MATRIX_KIND),
    )

    # ---- cache: an already-built matrix whose Parquet exists is reused wholesale.
    hit = reusable_output(
        db_engine,
        matrix_derivation,
        storage,
        run_id=run_id,
        policy=policy,
        uri_of=lambda row: (
            _existing_matrix_row(db_engine, row["artifact_id"]) or {}
        ).get("storage_uri"),
        what="Matrix",
    )
    existing = (
        _existing_matrix_row(db_engine, matrix_derivation.id)
        if hit is not None
        else None
    )
    if existing is not None:
        # The strict gap check depends on this run's grid, not on the Parquet, so a reused
        # matrix is checked again with its stored gap counts.
        check_history_gaps(
            target_history, (existing["metadata"] or {}).get(_HISTORY_GAPS_KEY)
        )
        logger.info(
            f"Matrix {matrix_derivation.id[:12]}… ({matrix_kind}) already built — reusing"
        )
        # A live matrix keeps its slices reachable, even when their files were collected.
        record_use(db_engine, run_id, [*slice_ids, *history_ids, matrix_derivation.id])
        return MatrixResult(
            matrix_artifact_id=matrix_derivation.id,
            feature_slice_artifact_ids=slice_ids,
            history_slice_artifact_ids=history_ids,
            storage_uri=existing["storage_uri"],
            num_entities=existing["num_entities"],
            num_features=existing["num_features"],
            feature_names=list(existing["feature_names"] or []),
            fit_based_stats=(existing["metadata"] or {}).get(_FIT_STATS_KEY, {}),
            cat_encodings=(existing["metadata"] or {}).get(_CAT_ENC_KEY, {}),
            history_gaps=(existing["metadata"] or {}).get(_HISTORY_GAPS_KEY, {}),
            cache_hit=True,
        )

    # The target-history gap check runs first, so a config with gaps fails before featurizer.
    # Its history slices are read or built here, before the matrix row lists them.
    history_pivot = _target_history_pivot(
        db_engine,
        run_id,
        target_history,
        history_derivs,
        cohort_config=cohort_config,
        cohort_artifact_id=cohort_artifact_id,
        source_pins=source_pins,
        storage=storage,
        storage_root=storage_root,
        policy=policy,
    )
    # Slices are read or built before the matrix row exists: a parent row must exist before
    # the matrix lists it. A slice failure marks only the slice rows this run owned 'failed'.
    slice_set = resolve_slices(
        db_engine,
        run_id,
        slice_derivs,
        featurizer_config=featurizer_config,
        cohort_config=cohort_config,
        cohort_artifact_id=cohort_artifact_id,
        source_pins=source_pins,
        storage=storage,
        storage_root=storage_root,
        # looked up at call time, so a test that wraps _run_featurizer sees every call
        run_featurizer=lambda *args, **kwargs: _run_featurizer(*args, **kwargs),
        target_id_of=_target_id_column,
        policy=policy,
    )

    begin_artifact(
        db_engine,
        matrix_derivation,
        kind=MATRIX_KIND,
        config=matrix_config,
        source_pins=source_pins,
        engine_versions=engine_versions_for(MATRIX_KIND),
        run_id=run_id,
        parents=[
            *slice_ids,
            *history_ids,
            cohort_artifact_id,
            labels_artifact_id,
            *([train_matrix_artifact_id] if train_matrix_artifact_id else []),
        ],
    )

    try:
        result = _assemble(
            db_engine=db_engine,
            featurizer_config=featurizer_config,
            slice_set=slice_set,
            cohort_artifact_id=cohort_artifact_id,
            labels_artifact_id=labels_artifact_id,
            imputation_policy=imputation_policy,
            matrix_kind=matrix_kind,
            as_of_dates=as_of_dates,
            label_timespan=label_timespan,
            train_matrix_artifact_id=train_matrix_artifact_id,
            matrix_artifact_id=matrix_derivation.id,
            storage=storage,
            storage_root=storage_root,
            target_history=target_history,
            history_pivot=history_pivot,
            missing_label_fill=missing_label_fill,
        )
        _insert_matrix_row(
            db_engine,
            matrix_artifact_id=matrix_derivation.id,
            matrix_kind=matrix_kind,
            result=result,
            label_timespan=label_timespan,
            lookback=lookback,
            run_id=run_id,
        )
        mark_built(
            db_engine,
            matrix_derivation.id,
            output_ref=result.storage_uri,
            kind=MATRIX_KIND,
            run_id=run_id,
        )
    except Exception:
        mark_failed(db_engine, matrix_derivation.id, kind=MATRIX_KIND, run_id=run_id)
        raise

    record_use(db_engine, run_id, [*slice_ids, *history_ids, matrix_derivation.id])
    logger.info(
        f"Built {matrix_kind} matrix {matrix_derivation.id[:12]}… —"
        + f" {result.num_entities} rows × {result.num_features} features -> {result.storage_uri}"
    )
    return MatrixResult(
        matrix_artifact_id=matrix_derivation.id,
        feature_slice_artifact_ids=slice_ids,
        history_slice_artifact_ids=history_ids,
        storage_uri=result.storage_uri,
        num_entities=result.num_entities,
        num_features=result.num_features,
        feature_names=result.feature_names,
        fit_based_stats=result.fit_based_stats,
        cat_encodings=result.cat_encodings,
        cache_hit=False,
        history_gaps=result.history_gaps,
    )


def _target_history_pivot(
    db_engine: DictRowPool,
    run_id: str,
    target_history: TargetHistory,
    history_derivs: Mapping[date, Derivation],
    *,
    cohort_config: Mapping[str, Any],
    cohort_artifact_id: str,
    source_pins: Mapping[str, str | None] | None,
    storage: StorageAdapter,
    storage_root: str,
    policy: str,
):
    """Place and gap-check the raw target-history series, before any feature is computed.

    A config whose history has gaps then fails before featurizer runs and long before any
    model is fitted. The series is read from the matrix's history slices, built where
    missing (#111). It is restricted to the cohort's pairs, like the features: an entity
    outside the cohort never reaches the matrix, so its gaps must not fail the build (#108).
    ``None`` without a ``history_query``.
    """
    if not target_history.history_query:
        return None
    if not target_history.history_period:
        raise ValueError(
            "a history_query needs history_period (for example '1 month') to place the"
            + " series on the calendar"
        )
    series = resolve_history_slices(
        db_engine,
        run_id,
        history_derivs,
        history_query=target_history.history_query,
        cohort_config=cohort_config,
        cohort_artifact_id=cohort_artifact_id,
        source_pins=source_pins,
        storage=storage,
        storage_root=storage_root,
        policy=policy,
    ).frame
    history_pivot = pivot_series_to_history_columns(
        series,
        target_history.series_width,
        target_history.history_period,
        target_history.fill_missing_periods,
    )
    check_history_gaps(target_history, history_pivot.summary())
    if history_pivot.n_series_with_gaps:
        logger.warning(
            f"{history_pivot.n_series_with_gaps} of {history_pivot.n_series} target-history"
            + " series have missing periods; fill_missing_periods ="
            + f" {target_history.fill_missing_periods!r}"
        )
    return history_pivot


def _attach_reserved(design, reserved):
    """Left-join reserved target-history columns onto ``design`` on ``(entity_id, as_of_date)``.

    Casts the reserved frame's ``entity_id`` to the design's dtype so the polars join keys match.
    Crucially, when the reserved frame has the columns but **no data rows** (e.g. the earliest
    as_of_dates have no admissible prior labels — cold start at the start of history), the
    columns are still attached as all-NULL so the estimator seam finds them (ADR-0030) rather
    than crashing; the baseline then forecasts NaN for those rows. A reserved frame carrying no
    non-key columns at all (nothing to attach) is a genuine no-op.
    """
    import polars as pl

    reserved_cols = [c for c in reserved.columns if c not in ("entity_id", _AS_OF_COL)]
    if not reserved_cols:
        return design
    if reserved.height == 0:
        return design.with_columns(
            pl.lit(None).cast(pl.Float64).alias(c) for c in reserved_cols
        )
    reserved = reserved.with_columns(
        pl.col("entity_id").cast(design.schema["entity_id"]),
        pl.col(_AS_OF_COL).cast(pl.Date),
    )
    return design.join(reserved, on=["entity_id", _AS_OF_COL], how="left")


def _assemble(
    db_engine: DictRowPool,
    featurizer_config: Mapping[str, Any],
    slice_set: SliceSet,
    cohort_artifact_id: str,
    labels_artifact_id: str,
    imputation_policy: ImputationPolicy,
    matrix_kind: str,
    as_of_dates: Sequence[date],
    label_timespan: str,
    train_matrix_artifact_id: str | None,
    matrix_artifact_id: str,
    storage: StorageAdapter,
    storage_root: str,
    target_history: TargetHistory = NO_TARGET_HISTORY,
    history_pivot=None,
    missing_label_fill: int | None = None,
) -> MatrixResult:
    """The assembly itself: slices → fit-free pass ⋈ cohort ⋈ labels, impute, write Parquet."""
    import polars as pl
    from featurizer.imputation import impute_arrow

    # featurizer's own fit-free pass over the matrix's concatenated raw slices: the same
    # call to_arrow(impute=True) makes, over the same rows, so the __missing indicators
    # depend on this matrix's rows only.
    target_id_col = slice_set.target_id_col
    feature_table = impute_arrow(
        slice_set.table, key_columns=(_AS_OF_COL, target_id_col)
    )
    features = pl.from_arrow(feature_table)
    assert isinstance(features, pl.DataFrame)  # from_arrow(Table) is a frame
    # Normalize the target id to triage's universal ``entity_id`` for joining.
    if target_id_col != "entity_id":
        # An event-grain target (e.g. the visit-level regime: id = event_id) can carry a
        # passthrough column literally named entity_id — its relationship key to the
        # parent entity. It is a join key, never a feature; drop it or the rename below
        # duplicates the universal id column.
        if "entity_id" in features.columns:
            features = features.drop("entity_id")
        features = features.rename({target_id_col: "entity_id"})
    features = features.with_columns(pl.col(_AS_OF_COL).cast(pl.Date))

    cohort = _load_cohort(db_engine, cohort_artifact_id)
    labels = _load_labels(db_engine, labels_artifact_id, label_timespan)

    # cohort is the selection mask (inner join); labels carry the target (left join keeps a
    # cohort row whose label is unknown — a NULL outcome — rather than dropping it).
    design = features.join(cohort, on=["entity_id", _AS_OF_COL], how="inner").join(
        labels, on=["entity_id", _AS_OF_COL], how="left"
    )
    # include_missing_labels_in_train_as (#21, DSSG semantics): a train matrix may count its
    # unlabeled rows as 0 or 1. build_matrix refuses the fill on any other kind of matrix.
    if missing_label_fill is not None:
        n_filled = design.get_column("outcome").null_count()
        design = design.with_columns(
            pl.col("outcome").fill_null(float(missing_label_fill))
        )
        logger.info(
            f"Filled {n_filled} unlabeled train row(s) with {missing_label_fill}"
            + " (label_config.include_missing_labels_in_train_as)"
        )

    target_temporal_ix = _target_temporal_ix(featurizer_config)
    unmatched = _cohort_rows_without_features(cohort, features, as_of_dates)
    if unmatched.height:
        logger.warning(
            _unmatched_cohort_message(unmatched, matrix_kind, target_temporal_ix)
        )
    feature_columns = _feature_columns(
        features.columns, "entity_id", target_temporal_ix
    )
    # Excluded from the feature set above, and dropped from the frame here so it does not ride
    # along in the Parquet either — the behaviour the leak guard used to produce, minus the
    # warning the user could not act on (#12).
    if target_temporal_ix and target_temporal_ix in design.columns:
        design = design.drop(target_temporal_ix)

    # Categorical encoding FIRST — turn direct-categorical *strings* into ordinal codes
    # (train-fit, reused for test) so the matrix Parquet is fully numeric for sklearn
    # (adapter-spec §4). Column names are unchanged (ordinal), so feature_columns still holds.
    cat_encodings = _resolve_cat_encodings(
        db_engine=db_engine,
        design=design,
        feature_columns=feature_columns,
        train_matrix_artifact_id=train_matrix_artifact_id,
    )
    design = _apply_cat_encoding(design, cat_encodings)

    # A PostgreSQL boolean is already a 0/1 feature; cast it before the guard below rather than
    # letting the guard drop a column the config declared (#12).
    design, _cast_booleans = _cast_boolean_features(design, feature_columns)

    # Drop any feature column still non-numeric after categorical encoding — the target entity's
    # temporal_ix leaks through featurizer as a Date-typed *feature*, and sklearn needs a numeric
    # design matrix (model._design_X does frame.select(feature_names).to_numpy(), no dtype
    # filter). Post cat-encoding every legitimate feature is numeric, so a residual non-numeric
    # column is a leak: drop it from BOTH the feature set and the written Parquet. Keys/labels
    # are never in feature_columns, so they are untouched.
    numeric_feature_columns = _numeric_feature_columns(design, feature_columns)
    leaked = [c for c in feature_columns if c not in numeric_feature_columns]
    if leaked:
        design = design.drop(leaked)
    feature_columns = numeric_feature_columns

    fitted = _resolve_fit_stats(
        db_engine=db_engine,
        design=design,
        feature_columns=feature_columns,
        imputation_policy=imputation_policy,
        matrix_kind=matrix_kind,
        train_matrix_artifact_id=train_matrix_artifact_id,
    )
    design = _apply_fit_based(design, feature_columns, fitted)
    # Apply the policy's fit-free fills (zero/constant) on top of featurizer's narrower
    # count-like zero-fill — closes the recency/tenure NULL gap (ADR-0009). Leakage-safe.
    design = _apply_fit_free(design, feature_columns, imputation_policy)
    _check_no_nulls_remain(design, feature_columns, imputation_policy)

    # The missing-value flags of the features whose rule asks for one become features (#117).
    flag_columns = _missing_flag_columns(feature_columns, imputation_policy)
    design = _align_missing_flags(design, flag_columns)
    feature_columns = feature_columns + flag_columns

    # Target-history (ADR-0030): attach the reserved columns the time-series baselines read.
    # Joined AFTER feature_columns/imputation, so they are never features, never imputed, and
    # never checked for NULLs (their missingness is structural, baseline-owned) — but they DO
    # land in the written Parquet for the estimator seam (model._history_design_X) to read.
    if target_history.n_lags > 0:
        lags = build_target_history_lags(
            db_engine,
            labels_artifact_id,
            as_of_dates,
            label_timespan,
            target_history.n_lags,
        )
        design = _attach_reserved(design, lags)
    if history_pivot is not None:
        design = _attach_reserved(design, history_pivot.frame)

    # Row order must not depend on which slices hit: an order-sensitive estimator (bootstrap
    # sampling) would otherwise train different models under one matrix identity.
    design = design.sort([_AS_OF_COL, "entity_id"])

    storage_uri = storage.join(storage_root, f"{as_uuid(matrix_artifact_id)}.parquet")
    write_parquet(storage, storage_uri, design)

    return MatrixResult(
        matrix_artifact_id=matrix_artifact_id,
        feature_slice_artifact_ids=slice_set.ids,
        storage_uri=storage_uri,
        num_entities=design.height,
        num_features=len(feature_columns),
        feature_names=feature_columns,
        fit_based_stats=fitted,
        cat_encodings=cat_encodings,
        cache_hit=False,
        history_gaps=history_pivot.summary() if history_pivot is not None else {},
    )


def _resolve_fit_stats(
    db_engine: DictRowPool,
    design,
    feature_columns: Sequence[str],
    imputation_policy: ImputationPolicy,
    matrix_kind: str,
    train_matrix_artifact_id: str | None,
) -> dict[str, dict[str, Any]]:
    """The fitted statistics for this matrix — the leakage boundary in one place.

    * **Train matrix**: compute each fit-based feature's statistic over *these* rows (the
      train split) and return them for persistence.
    * **Test matrix**: do **not** compute — read the train matrix's persisted stats from its
      ``triage.matrices.metadata`` and reuse them verbatim. Recomputing here would refit on
      the test split — exactly the ADR-0009 leak.
    """
    if not imputation_policy.requires_fit():
        return {}

    if train_matrix_artifact_id is not None:
        train_meta = _existing_matrix_row(db_engine, train_matrix_artifact_id)
        stats = (train_meta["metadata"] or {}).get(_FIT_STATS_KEY, {})
        logger.info(
            f"Test matrix reusing {len(stats)} train-fitted imputation stat(s)"
            + " (no refit on test — ADR-0009 leakage boundary)"
        )
        return dict(stats)

    fitted: dict[str, dict[str, Any]] = {}
    for feature in feature_columns:
        rule = imputation_policy.resolve(_metric_of(feature))
        if not rule.fits_on_train:
            continue
        value = _fit_statistic(design, feature, rule)
        fitted[feature] = {"stat": rule.type, "value": value}
    logger.info(f"Train matrix fitted {len(fitted)} imputation statistic(s)")
    return fitted


def _load_cohort(db_engine: DictRowPool, cohort_artifact_id: str):
    """The cohort selection mask as a Polars frame: (entity_id, as_of_date)."""
    import polars as pl

    with db_engine.connection() as conn:
        rows = conn.execute(
            "select entity_id, as_of_date from triage.cohorts"
            + " where cohort_hash = %(h)s",
            {"h": cohort_artifact_id},
        ).fetchall()
    return pl.DataFrame(
        {
            "entity_id": [r["entity_id"] for r in rows],
            _AS_OF_COL: [r["as_of_date"] for r in rows],
        },
        schema={"entity_id": pl.Int64, _AS_OF_COL: pl.Date},
    )


def _load_labels(db_engine: DictRowPool, labels_artifact_id: str, label_timespan: str):
    """The labels target as a Polars frame, filtered to this split's label_timespan.

    Carries all of ``outcome``/``duration``/``event_observed`` — the unused columns are NULL
    per the problem_type routing (ADR-0010) and harmless to join through.
    """
    import polars as pl

    with db_engine.connection() as conn:
        rows = conn.execute(
            "select entity_id, as_of_date, outcome, duration, event_observed"
            + " from triage.labels"
            + " where label_hash = %(h)s and label_timespan = cast(%(ts)s as interval)",
            {"h": labels_artifact_id, "ts": label_timespan},
        ).fetchall()
    return pl.DataFrame(
        {
            "entity_id": [r["entity_id"] for r in rows],
            _AS_OF_COL: [r["as_of_date"] for r in rows],
            "outcome": [r["outcome"] for r in rows],
            "duration": [r["duration"] for r in rows],
            "event_observed": [r["event_observed"] for r in rows],
        },
        schema={
            "entity_id": pl.Int64,
            _AS_OF_COL: pl.Date,
            "outcome": pl.Float64,
            "duration": pl.Float64,
            "event_observed": pl.Boolean,
        },
    )


def _existing_matrix_row(
    db_engine: DictRowPool, matrix_artifact_id: str
) -> dict[str, Any]:
    with db_engine.connection() as conn:
        row = conn.execute(
            "select storage_uri, num_entities, num_features, feature_names,"
            + " metadata from triage.matrices where matrix_uuid = %(u)s",
            {"u": as_uuid(matrix_artifact_id)},
        ).fetchone()
    if row is None:
        raise ValueError(
            f"matrix artifact {matrix_artifact_id!r} has no triage.matrices row —"
            + " was it built? (a test matrix needs its train parent's stats)"
        )
    return dict(row)


def _insert_matrix_row(
    db_engine: DictRowPool,
    matrix_artifact_id: str,
    matrix_kind: str,
    result: MatrixResult,
    label_timespan: str,
    lookback: str | None,
    run_id: str,
) -> None:
    metadata = {
        _FIT_STATS_KEY: result.fit_based_stats,
        _CAT_ENC_KEY: result.cat_encodings,
    }
    if result.history_gaps:
        metadata[_HISTORY_GAPS_KEY] = result.history_gaps
    with db_engine.connection() as conn:
        conn.execute(
            "insert into triage.matrices"
            + " (matrix_uuid, artifact_id, matrix_kind, storage_uri, storage_format,"
            + "  num_entities, num_features, feature_names, label_timespan, lookback,"
            + "  metadata, built_by_run)"
            + " values (%(uuid)s, %(artifact_id)s, cast(%(kind)s as triage.split_kind),"
            + "  %(storage_uri)s, 'parquet', %(num_entities)s, %(num_features)s, %(feature_names)s,"
            + "  cast(%(label_timespan)s as interval), cast(%(lookback)s as interval),"
            + "  cast(%(metadata)s as jsonb), %(run_id)s)"
            + " on conflict (matrix_uuid) do update set"
            + "  storage_uri = excluded.storage_uri,"
            + "  num_entities = excluded.num_entities,"
            + "  num_features = excluded.num_features,"
            + "  feature_names = excluded.feature_names,"
            + "  metadata = excluded.metadata",
            {
                "uuid": as_uuid(matrix_artifact_id),
                "artifact_id": matrix_artifact_id,
                "kind": matrix_kind,
                "storage_uri": result.storage_uri,
                "num_entities": result.num_entities,
                "num_features": result.num_features,
                "feature_names": result.feature_names,
                "label_timespan": label_timespan,
                "lookback": lookback,
                "metadata": _json(metadata),
                "run_id": run_id,
            },
        )


def _json(value: Any) -> str:
    import json

    return json.dumps(value)
