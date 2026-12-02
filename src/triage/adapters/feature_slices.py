"""Feature slices: featurizer output stored once per (featurizer config, cohort query, as_of_date).

A matrix used to run featurizer over every one of its dates on every cache miss. A label
change, an imputation change, or the expanding train windows of one Experiment therefore
recomputed features that had not changed. This module stores featurizer's raw output for one
date as one Parquet file, registered as a ``feature_group`` artifact, so every matrix that
contains that date reads the stored slice instead.

Identity
--------
A slice's identity is :func:`featurizer_identity` of the featurizer config, the cohort config
*without* its date list, the slice's ``as_of_date``, the source pins and the triage-pg and
featurizer versions. It leaves out the cohort artifact: that artifact's id covers the union of
every split date, so hashing it would rebuild every slice whenever the temporal grid changes.
Labels and the imputation policy are not part of it either. This rests on one invariant: the
cohort rows and the features at date ``d`` depend only on the cohort query, the featurizer
config, ``d`` and the source pins.

A slice has no ``triage.artifact_inputs`` edge to the cohort. Such an edge would feed the GC
liveness walk and keep an old grid's cohort alive for as long as a slice built under it is
live. Its provenance is the run that built it (``built_by_run``), whose ``run_artifacts`` list
the cohort it used.

Contents
--------
A slice holds ``to_arrow(impute=False)`` for the cohort's pairs at that date: column groups of
a sharded config merged, the target's carried identifier columns dropped, rows sorted by the
target id. featurizer's fit-free pass runs later, over the concatenation of a matrix's slices
(:func:`featurizer.imputation.impute_arrow`), so its ``__missing`` indicators depend on the
matrix's rows, exactly as when featurizer ran over all of the matrix's dates at once.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

from triage.artifacts import (
    begin_slice,
    cache_hit,
    get_artifact,
    mark_built,
    mark_failed_if_owner,
    record_use,
)
from triage.derivation import Derivation, as_uuid, derive, engine_versions_for
from triage.logging import get_logger
from triage.profiles.protocols import StorageAdapter
from triage.profiles.storage import read_arrow, write_arrow
from triage.util.db import DictRowPool

if TYPE_CHECKING:
    import pyarrow as pa

logger = get_logger(__name__)

__all__ = [
    "FEATURE_GROUP_KIND",
    "DateArtifacts",
    "SliceSet",
    "featurizer_identity",
    "featurizer_only",
    "resolve_date_artifacts",
    "resolve_slices",
    "reusable_output",
    "slice_derivation",
]

FEATURE_GROUP_KIND = "feature_group"

_AS_OF_COL = "as_of_date"

# (kind, run) pairs already told that unpinned sources limit reuse to the run itself.
_VOLATILE_NOTICE_RUNS: set[tuple[str, str]] = set()


def featurizer_only(feature_config: Mapping[str, Any]) -> dict[str, Any]:
    """The featurizer ER-graph config with the triage-pg-only ``feature_groups`` key removed.

    featurizer must never see ``feature_groups``: it would reject the unknown key. Feature
    groups choose columns at model time, so they must not enter feature identity either.
    """
    return {k: v for k, v in feature_config.items() if k != "feature_groups"}


def featurizer_identity(feature_config: Mapping[str, Any]) -> dict[str, Any]:
    """The featurizer config that enters slice and matrix identity.

    ``feature_groups`` is stripped and the boundary is forced to ``exclusive`` (as the
    rendered config is), so the hash does not depend on whether the caller supplied it.
    """
    cfg = featurizer_only(feature_config)
    cfg["as_of_boundary"] = "exclusive"
    return cfg


def slice_derivation(
    featurizer_config: Mapping[str, Any],
    cohort_config: Mapping[str, Any],
    as_of_date: date,
    source_pins: Mapping[str, str | None] | None = None,
) -> Derivation:
    """The identity of one feature slice. Grid-independent: no split dates, no cohort id."""
    return derive(
        kind=FEATURE_GROUP_KIND,
        config=slice_config(featurizer_config, cohort_config, as_of_date),
        parents=[],
        source_pins=source_pins,
        engine_versions=engine_versions_for(FEATURE_GROUP_KIND),
    )


def slice_config(
    featurizer_config: Mapping[str, Any],
    cohort_config: Mapping[str, Any],
    as_of_date: date,
) -> dict[str, Any]:
    """The config a slice row stores and hashes."""
    return {
        "featurizer": featurizer_identity(featurizer_config),
        "cohort": {k: v for k, v in cohort_config.items() if k != "as_of_dates"},
        "as_of_date": as_of_date.isoformat(),
    }


def reusable_output(
    db_engine: DictRowPool,
    derivation: Derivation,
    storage: StorageAdapter,
    *,
    run_id: str,
    policy: str = "exact",
    uri_of: Callable[[dict[str, Any]], str | None],
    what: str,
) -> dict[str, Any] | None:
    """The built artifact row for ``derivation`` whose file exists, else ``None``.

    ``status = 'built'`` alone is no proof of presence: outputs are deletable (GC, or an OS
    temp purge), so the file is checked and a missing one is rebuilt under the same identity.
    A volatile derivation (an unpinned source) is reused only within the run that built it;
    a later run always rebuilds it, because its sources may have changed.
    """
    if derivation.cacheable:
        row = cache_hit(db_engine, derivation, policy=policy)
    else:
        row = get_artifact(db_engine, derivation.id)
        if row is not None and not (
            row["status"] == "built" and str(row["built_by_run"]) == str(run_id)
        ):
            row = None
    if row is None:
        return None
    uri = uri_of(row)
    if uri and storage.exists(uri):
        return row
    logger.warning(
        f"{what} {derivation.id[:12]}… is marked built but its file is missing"
        + f" ({uri or '?'}) — rebuilding under the same identity"
    )
    return None


@dataclass(frozen=True)
class SliceSet:
    """What :func:`resolve_slices` returns: the matrix's raw feature rows and their slices."""

    ids: tuple[str, ...]
    table: pa.Table
    target_id_col: str
    n_hit: int
    n_built: int


def _date_ranges(table: pa.Table, dates: Sequence[date]) -> list[tuple[date, int, int]]:
    """``(date, start, length)`` of each date in ``table``, which is sorted by ``as_of_date``.

    A date with no rows gets length 0, so its slice is still written (empty, full schema).
    """
    import numpy as np
    import pyarrow as pa
    import pyarrow.compute as pc

    column = table.column(_AS_OF_COL)
    if not pa.types.is_date32(column.type):
        column = pc.cast(column, pa.date32())
    days = column.to_numpy().astype("datetime64[D]").astype(np.int64)
    epoch = date(1970, 1, 1)
    ranges = []
    for d in dates:
        key = (d - epoch).days
        start = int(np.searchsorted(days, key, side="left"))
        end = int(np.searchsorted(days, key, side="right"))
        ranges.append((d, start, end - start))
    return ranges


def _concat_strict(
    tables: Sequence[pa.Table], ids: Sequence[str], dates: Sequence[date]
) -> pa.Table:
    """Concatenate slices whose schemas are identical; raise naming the first difference."""
    import pyarrow as pa

    first = tables[0].schema
    for table, artifact_id, d in zip(tables[1:], ids[1:], dates[1:], strict=True):
        if table.schema.equals(first):
            continue
        names = set(first.names) | set(table.schema.names)
        differing = sorted(
            name
            for name in names
            if name not in first.names
            or name not in table.schema.names
            or first.field(name).type != table.schema.field(name).type
        ) or ["<column order>"]
        raise ValueError(
            f"feature slice {artifact_id[:12]}… for {d.isoformat()} does not match the"
            + f" schema of the slice for {dates[0].isoformat()}: column {differing[0]!r}"
            + f" differs ({len(differing)} in all). Its file was written under a different"
            + " featurizer output; collect it (triage gc) or reset the Experiment"
        )
    return pa.concat_tables(tables)


@dataclass(frozen=True)
class DateArtifacts:
    """What :func:`resolve_date_artifacts` returns: one table per date, in date order."""

    dates: tuple[date, ...]
    ids: tuple[str, ...]
    tables: tuple[pa.Table, ...]
    owned: tuple[date, ...]
    n_hit: int
    n_built: int


def resolve_date_artifacts(
    db_engine: DictRowPool,
    run_id: str,
    derivs: Mapping[date, Derivation],
    *,
    kind: str,
    subdir: str,
    what: str,
    config_of: Callable[[date], Mapping[str, Any]],
    build: Callable[[Sequence[date]], Iterable[tuple[date, pa.Table]]],
    source_pins: Mapping[str, str | None] | None,
    storage: StorageAdapter,
    storage_root: str,
    volatile_notice: str,
    policy: str = "exact",
) -> DateArtifacts:
    """Read the per-date artifacts of ``derivs`` that exist; build and store the rest.

    The kind-agnostic core of feature slices and history slices. For each date it reuses a
    built artifact whose file exists, else claims the row (:func:`begin_slice`, which never
    demotes a row another run has built). ``build(owned)`` then yields ``(date, table)`` for
    the dates this call owns, each exactly once and in any grouping: featurizer computes all
    of them in one call, the history query one date at a time. Each table is written to
    ``<storage_root>/<subdir>/<uuid>.parquet`` and marked built as it arrives, so a failure
    keeps the dates already finished; the owned dates not yet written are marked failed and
    the error propagates.
    """
    dates = sorted(derivs)
    hits: dict[date, str] = {}
    stale: set[date] = set()
    for d in dates:
        deriv = derivs[d]
        row = reusable_output(
            db_engine,
            deriv,
            storage,
            run_id=run_id,
            policy=policy,
            uri_of=lambda r: r.get("output_ref"),
            what=what,
        )
        if row is not None:
            hits[d] = row["output_ref"]
            continue
        existing = get_artifact(db_engine, deriv.id)
        if existing is not None and existing["status"] == "built":
            stale.add(d)  # built, but its file is gone (or volatile from another run)
        notice_key = (kind, str(run_id))
        if not deriv.cacheable and notice_key not in _VOLATILE_NOTICE_RUNS:
            _VOLATILE_NOTICE_RUNS.add(notice_key)
            logger.info(volatile_notice)

    owned: list[date] = []
    for d in dates:
        if d in hits:
            continue
        if begin_slice(
            db_engine,
            derivs[d],
            config=config_of(d),
            source_pins=source_pins,
            engine_versions=engine_versions_for(kind),
            run_id=run_id,
            reclaim_built=d in stale,
            kind=kind,
        ):
            owned.append(d)
        else:  # another run built it meanwhile
            row = get_artifact(db_engine, derivs[d].id)
            assert row is not None
            hits[d] = row["output_ref"]

    fresh: dict[date, pa.Table] = {}
    if owned:
        owned_set = set(owned)
        try:
            for d, table in build(owned):
                if d not in owned_set or d in fresh:
                    raise AssertionError(
                        f"{what} build yielded {d.isoformat()}, which this call does not"
                        + " own or has already written"
                    )
                uri = storage.join(
                    storage_root, subdir, f"{as_uuid(derivs[d].id)}.parquet"
                )
                write_arrow(storage, uri, table)
                mark_built(
                    db_engine, derivs[d].id, output_ref=uri, kind=kind, run_id=run_id
                )
                fresh[d] = table
            missing = [d.isoformat() for d in owned if d not in fresh]
            if missing:
                raise AssertionError(
                    f"{what} build yielded no table for {', '.join(missing)}"
                )
        except Exception as exc:
            for d in owned:
                if d in fresh:
                    continue
                try:
                    if not mark_failed_if_owner(
                        db_engine, derivs[d].id, run_id, kind=kind
                    ):
                        logger.warning(
                            f"{what} {derivs[d].id[:12]}… is no longer this run's;"
                            + " left as is"
                        )
                except Exception as cleanup:  # noqa: BLE001 — attached, never swallowed
                    exc.add_note(
                        f"marking {what.lower()} {derivs[d].id[:12]}… failed also raised:"
                        + f" {cleanup!r}"
                    )
            raise

    tables = tuple(
        fresh[d] if d in fresh else read_arrow(storage, hits[d]) for d in dates
    )
    ids = tuple(derivs[d].id for d in dates)
    record_use(db_engine, run_id, list(ids))
    return DateArtifacts(
        dates=tuple(dates),
        ids=ids,
        tables=tables,
        owned=tuple(owned),
        n_hit=len(dates) - len(fresh),
        n_built=len(fresh),
    )


def resolve_slices(
    db_engine: DictRowPool,
    run_id: str,
    derivs: Mapping[date, Derivation],
    *,
    featurizer_config: Mapping[str, Any],
    cohort_config: Mapping[str, Any],
    cohort_artifact_id: str,
    source_pins: Mapping[str, str | None] | None,
    storage: StorageAdapter,
    storage_root: str,
    run_featurizer: Callable[..., tuple[pa.Table, str]],
    target_id_of: Callable[[Mapping[str, Any]], str],
    policy: str = "exact",
) -> SliceSet:
    """Read the slices of ``derivs`` that exist and build the missing ones in one call.

    featurizer runs once over the cohort pairs of every date this call takes ownership of,
    never once per date. Its output is sorted once and cut into zero-copy per-date views, so
    peak memory is one copy of the raw table.

    ``run_featurizer(db, config, dates, cohort_id, impute=False)`` returns the raw table and
    the target id column, with column groups merged and carried keys dropped.
    ``target_id_of(config)`` names the target id when every slice hits and featurizer does
    not run. Both come from the matrix adapter, which owns the featurizer seam.
    """
    target_id_col: str | None = None
    n_pairs = 0

    def build(owned: Sequence[date]) -> Iterator[tuple[date, pa.Table]]:
        nonlocal target_id_col, n_pairs
        raw, target_id_col = run_featurizer(
            db_engine, featurizer_config, list(owned), cohort_artifact_id, impute=False
        )
        n_pairs = raw.num_rows
        raw = raw.sort_by([(_AS_OF_COL, "ascending"), (target_id_col, "ascending")])
        for d, start, length in _date_ranges(raw, owned):
            yield d, raw.slice(start, length)

    resolved = resolve_date_artifacts(
        db_engine,
        run_id,
        derivs,
        kind=FEATURE_GROUP_KIND,
        subdir="features",
        what="Feature slice",
        config_of=lambda d: slice_config(featurizer_config, cohort_config, d),
        build=build,
        source_pins=source_pins,
        storage=storage,
        storage_root=storage_root,
        volatile_notice="Unpinned sources: stored features are reused only within this run",
        policy=policy,
    )
    if target_id_col is None:
        target_id_col = target_id_of(featurizer_config)
    table = _concat_strict(resolved.tables, resolved.ids, resolved.dates)
    logger.info(
        f"{len(resolved.dates)} feature slices: {resolved.n_hit} reused,"
        + f" {resolved.n_built} built"
        + f" (featurizer over {len(resolved.owned)} dates, {n_pairs} pairs)"
    )
    return SliceSet(
        ids=resolved.ids,
        table=table,
        target_id_col=target_id_col,
        n_hit=resolved.n_hit,
        n_built=resolved.n_built,
    )
