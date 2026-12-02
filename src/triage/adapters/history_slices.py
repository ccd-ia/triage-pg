"""History slices: the target-history series stored once per (history query, cohort query, as_of_date).

A matrix with a ``history_query`` used to run that query for every one of its dates on every
cache miss, so a date shared by seven train windows was queried seven times (#111). This module
stores the raw long series of one date as one Parquet file, registered as a
``target_history`` artifact, so every matrix that contains that date reads the stored series.
It is the second kind on the per-date store that :mod:`triage.adapters.feature_slices` built
for features, and it shares that module's claim, reuse and failure logic
(:func:`~triage.adapters.feature_slices.resolve_date_artifacts`).

Identity
--------
A history slice's identity is the ``history_query`` text, the cohort config *without* its date
list, the slice's ``as_of_date``, the source pins and the triage-pg version. This rests on one
invariant: the series at date ``d`` depends only on the history query, the cohort query, ``d``
and the source pins. The query is rendered at ``d`` and restricted to the cohort's entities at
``d`` (#108), and those entities depend only on the cohort query and ``d``.

The labels, the temporal grid, ``history_period``, ``history_series_width``,
``fill_missing_periods`` and the lag count stay out of it. The calendar placement and the gap
check act per matrix, over the concatenated slices, so changing any of them reuses every slice.
Like a feature slice, a history slice has no input edge to the cohort, so an old grid's cohort
does not stay live in GC through it; its provenance is the run that built it.

Contents
--------
A slice holds :func:`~triage.adapters.target_history.history_series_for_date` for its date:
``entity_id, as_of_date, period, value``, sorted by ``(entity_id, period)``. A date with no
rows stores an empty file with that schema.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

from triage.adapters.feature_slices import resolve_date_artifacts
from triage.adapters.target_history import (
    history_series_for_date,
    history_series_schema,
    validate_history_query,
)
from triage.derivation import Derivation, derive, engine_versions_for
from triage.logging import get_logger
from triage.profiles.protocols import StorageAdapter
from triage.util.db import DictRowPool

if TYPE_CHECKING:
    import pyarrow as pa

logger = get_logger(__name__)

__all__ = [
    "HISTORY_KIND",
    "HistorySliceSet",
    "history_slice_config",
    "history_slice_derivation",
    "resolve_history_slices",
]

HISTORY_KIND = "target_history"


def history_slice_config(
    history_query: str, cohort_config: Mapping[str, Any], as_of_date: date
) -> dict[str, Any]:
    """The config a history slice row stores and hashes."""
    return {
        "history_query": history_query,
        "cohort": {k: v for k, v in cohort_config.items() if k != "as_of_dates"},
        "as_of_date": as_of_date.isoformat(),
    }


def history_slice_derivation(
    history_query: str,
    cohort_config: Mapping[str, Any],
    as_of_date: date,
    source_pins: Mapping[str, str | None] | None = None,
) -> Derivation:
    """The identity of one history slice. Grid-independent: no split dates, no cohort id."""
    return derive(
        kind=HISTORY_KIND,
        config=history_slice_config(history_query, cohort_config, as_of_date),
        parents=[],
        source_pins=source_pins,
        engine_versions=engine_versions_for(HISTORY_KIND),
    )


@dataclass(frozen=True)
class HistorySliceSet:
    """What :func:`resolve_history_slices` returns: the matrix's long series and its slices.

    ``frame`` is the Polars frame ``entity_id, as_of_date, period, value`` sorted by
    ``(entity_id, as_of_date, period)``, the same frame
    :func:`~triage.adapters.target_history.build_target_history_series` returns.
    """

    ids: tuple[str, ...]
    frame: Any
    n_hit: int
    n_built: int


def _arrow_schema() -> pa.Schema:
    import pyarrow as pa

    return pa.schema(
        [
            ("entity_id", pa.int64()),
            ("as_of_date", pa.date32()),
            ("period", pa.date32()),
            ("value", pa.float64()),
        ]
    )


def _check_schema(table: pa.Table, artifact_id: str, d: date) -> None:
    """Raise when a stored slice was written under a different series schema."""
    expected = _arrow_schema()
    if table.schema.equals(expected, check_metadata=False):
        return
    raise ValueError(
        f"history slice {artifact_id[:12]}… for {d.isoformat()} does not have the series"
        + f" schema ({expected}); it has ({table.schema}). Its file was written by a"
        + " different triage-pg; collect it (triage gc) or reset the Experiment"
    )


def resolve_history_slices(
    db_engine: DictRowPool,
    run_id: str,
    derivs: Mapping[date, Derivation],
    *,
    history_query: str,
    cohort_config: Mapping[str, Any],
    cohort_artifact_id: str,
    source_pins: Mapping[str, str | None] | None,
    storage: StorageAdapter,
    storage_root: str,
    policy: str = "exact",
) -> HistorySliceSet:
    """Read the history slices of ``derivs`` that exist and build the missing ones.

    The query runs once per date this call takes ownership of, on one connection, and each
    date is written and marked built before the next query starts: a failure on a late date
    keeps the dates already finished.
    """
    import polars as pl

    validate_history_query(history_query)

    def build(owned: Sequence[date]) -> Iterator[tuple[date, pa.Table]]:
        with db_engine.connection() as conn:
            for d in owned:
                day = history_series_for_date(
                    conn, history_query, d, cohort_artifact_id
                )
                yield d, day.to_arrow().cast(_arrow_schema())

    resolved = resolve_date_artifacts(
        db_engine,
        run_id,
        derivs,
        kind=HISTORY_KIND,
        subdir=HISTORY_KIND,
        what="History slice",
        config_of=lambda d: history_slice_config(history_query, cohort_config, d),
        build=build,
        source_pins=source_pins,
        storage=storage,
        storage_root=storage_root,
        volatile_notice=(
            "Unpinned sources: stored history series are reused only within this run"
        ),
        policy=policy,
    )
    for table, artifact_id, d in zip(
        resolved.tables, resolved.ids, resolved.dates, strict=True
    ):
        _check_schema(table, artifact_id, d)
    frames = [pl.DataFrame(table) for table in resolved.tables]
    schema = history_series_schema()
    frame = (
        pl.concat(frames).sort(["entity_id", "as_of_date", "period"])
        if frames
        else pl.DataFrame(schema=schema)
    )
    logger.info(
        f"{len(resolved.dates)} history slices: {resolved.n_hit} reused,"
        + f" {resolved.n_built} built (history_query over {resolved.n_built} dates)"
    )
    return HistorySliceSet(
        ids=resolved.ids,
        frame=frame,
        n_hit=resolved.n_hit,
        n_built=resolved.n_built,
    )
