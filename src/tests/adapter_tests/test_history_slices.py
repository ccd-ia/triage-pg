"""History slices: the target-history series stored once per as_of_date and reused (#111).

The history query is counted by wrapping ``history_series_for_date`` where the slice module
calls it, once per date it builds. Every case runs on the two-entity schema of
``test_matrix_assembler`` through ``build_matrix`` or :func:`resolve_history_slices`.
"""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl
import pytest

import triage.adapters.history_slices as hs
from tests.adapter_tests.test_feature_slice_reuse import (
    GRID,
    PINS,
    SPLITS,
    _build,
    _cohort,
    _labels,
    _setup,
)
from tests.adapter_tests.test_matrix_assembler import ORDERS_HISTORY
from triage.adapters.history_slices import (
    history_slice_derivation,
    resolve_history_slices,
)
from triage.adapters.imputation import ImputationPolicy
from triage.adapters.target_history import TargetHistory, build_target_history_series
from triage.artifacts import get_artifact
from triage.profiles.storage import LocalStorage

HISTORY = TargetHistory(
    history_query=ORDERS_HISTORY,
    series_width=4,
    history_period="1 month",
    fill_missing_periods="zero",
)


class _HistoryCalls:
    """Every date the history query ran for, in call order."""

    def __init__(self, monkeypatch) -> None:
        self.dates: list[date] = []
        real = hs.history_series_for_date

        def wrapped(conn, template, as_of_date, cohort_artifact_id=None):
            self.dates.append(as_of_date)
            return real(conn, template, as_of_date, cohort_artifact_id)

        monkeypatch.setattr(hs, "history_series_for_date", wrapped)


def _cohort_config(engine, cohort: str) -> dict[str, Any]:
    row = get_artifact(engine, cohort)
    assert row is not None
    return dict(row["config"])


def _resolve(engine, run_id, cohort, dates, root, *, query=ORDERS_HISTORY, pins=PINS):
    cohort_cfg = _cohort_config(engine, cohort)
    return resolve_history_slices(
        engine,
        run_id,
        {d: history_slice_derivation(query, cohort_cfg, d, pins) for d in dates},
        history_query=query,
        cohort_config=cohort_cfg,
        cohort_artifact_id=cohort,
        source_pins=pins,
        storage=LocalStorage(),
        storage_root=str(root),
    )


def _parents(engine, artifact_id: str) -> dict[str, list[str]]:
    with engine.connection() as conn:
        rows = conn.execute(
            "select a.kind::text as kind, a.artifact_id from triage.artifact_inputs i"
            " join triage.artifacts a on a.artifact_id = i.parent_id"
            " where i.artifact_id = %s order by a.artifact_id",
            (artifact_id,),
        ).fetchall()
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["kind"], []).append(r["artifact_id"])
    return out


def _statuses(engine, ids) -> list[str]:
    statuses = []
    for artifact_id in ids:
        row = get_artifact(engine, artifact_id)
        statuses.append(row["status"] if row else None)
    return statuses


# ---------------------------------------------------------------- (a)–(c) reuse


def test_overlapping_splits_run_the_history_query_once_per_date(
    db_pool_greenfield, tmp_path, monkeypatch
):
    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)
    calls = _HistoryCalls(monkeypatch)
    for train_dates, test_dates in SPLITS:
        train = _build(
            engine,
            run_id,
            cohort,
            labels,
            train_dates,
            tmp_path,
            target_history=HISTORY,
        )
        assert len(train.history_slice_artifact_ids) == len(train_dates)
        _build(
            engine,
            run_id,
            cohort,
            labels,
            test_dates,
            tmp_path,
            kind="test",
            train=train.matrix_artifact_id,
            target_history=HISTORY,
        )
    old_count = sum(len(a) + len(b) for a, b in SPLITS)
    assert old_count == 14
    assert sorted(calls.dates) == GRID  # 5 executions, one per unique date


def test_label_and_imputation_changes_run_no_history_query(
    db_pool_greenfield, tmp_path, monkeypatch
):
    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)
    first = _build(
        engine, run_id, cohort, labels, GRID[:3], tmp_path, target_history=HISTORY
    )
    calls = _HistoryCalls(monkeypatch)

    from tests.adapter_tests.test_matrix_assembler import LABEL_QUERY

    other_labels = _labels(
        engine, run_id, cohort, GRID, query=LABEL_QUERY + " and outcome >= 0"
    )
    relabeled = _build(
        engine, run_id, cohort, other_labels, GRID[:3], tmp_path, target_history=HISTORY
    )
    mean = ImputationPolicy.model_validate(
        {"all": {"type": "zero"}, "mean": {"type": "mean"}}
    )
    reimputed = _build(
        engine,
        run_id,
        cohort,
        labels,
        GRID[:3],
        tmp_path,
        policy=mean,
        target_history=HISTORY,
    )
    for other in (relabeled, reimputed):
        assert other.matrix_artifact_id != first.matrix_artifact_id
        assert not other.cache_hit
        assert other.history_slice_artifact_ids == first.history_slice_artifact_ids
    assert calls.dates == []


def test_grid_change_runs_only_the_new_dates(db_pool_greenfield, tmp_path, monkeypatch):
    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)
    _build(engine, run_id, cohort, labels, GRID[:3], tmp_path, target_history=HISTORY)

    shifted = [GRID[1], GRID[2], date(2014, 6, 1), date(2014, 7, 1)]
    cohort_b = _cohort(engine, run_id, shifted)
    labels_b = _labels(engine, run_id, cohort_b, shifted)
    calls = _HistoryCalls(monkeypatch)
    _build(
        engine, run_id, cohort_b, labels_b, shifted, tmp_path, target_history=HISTORY
    )
    assert calls.dates == [date(2014, 6, 1), date(2014, 7, 1)]


# ---------------------------------------------------------------- (d)–(e) contents


def test_cold_warm_and_partial_builds_give_byte_identical_matrices(
    db_pool_greenfield, tmp_path, monkeypatch
):
    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)
    calls = _HistoryCalls(monkeypatch)

    cold = _build(
        engine, run_id, cohort, labels, GRID[1:4], tmp_path, target_history=HISTORY
    )
    cold_bytes = Path(cold.storage_uri).read_bytes()
    Path(cold.storage_uri).unlink()  # the matrix goes, its slices stay
    warm = _build(
        engine, run_id, cohort, labels, GRID[1:4], tmp_path, target_history=HISTORY
    )
    assert warm.matrix_artifact_id == cold.matrix_artifact_id
    assert not warm.cache_hit
    assert Path(warm.storage_uri).read_bytes() == cold_bytes
    assert calls.dates == GRID[1:4]

    # Partial: the slices of GRID[1:3] are stored and GRID[0] is new. A fresh run builds the
    # same matrix from scratch in another root; both files are equal.
    partial = _build(
        engine, run_id, cohort, labels, GRID[:3], tmp_path, target_history=HISTORY
    )
    assert calls.dates[-1:] == [GRID[0]]
    partial_bytes = Path(partial.storage_uri).read_bytes()
    Path(partial.storage_uri).unlink()
    with engine.connection() as conn:
        conn.execute(
            "update triage.artifacts set status = 'failed' where kind = 'target_history'"
        )
    fresh = _build(
        engine, run_id, cohort, labels, GRID[:3], tmp_path, target_history=HISTORY
    )
    assert calls.dates[-3:] == GRID[:3]
    assert Path(fresh.storage_uri).read_bytes() == partial_bytes


def test_stored_series_equals_the_unstored_series(db_pool_greenfield, tmp_path):
    """The frame read from slices equals build_target_history_series over the same dates."""
    engine = db_pool_greenfield
    run_id, cohort, _ = _setup(engine)
    _resolve(engine, run_id, cohort, GRID[1:3], tmp_path)  # two dates stored first
    stored = _resolve(engine, run_id, cohort, GRID, tmp_path)
    assert (stored.n_hit, stored.n_built) == (2, 3)
    direct = build_target_history_series(
        engine, ORDERS_HISTORY, GRID, cohort_artifact_id=cohort
    )
    assert stored.frame.height > 0
    assert stored.frame.equals(direct)


NULL_NAN_HISTORY = (
    "select entity_id, period, value from (values"
    " (1, date '2013-12-01', null::float8),"
    " (2, date '2013-12-01', 'NaN'::float8),"
    " (3, date '2013-12-01', 7.5::float8)) t(entity_id, period, value)"
    " where period < {as_of_date}"
)


def test_null_and_nan_values_round_trip(db_pool_greenfield, tmp_path):
    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)
    cold = _resolve(engine, run_id, cohort, GRID[:2], tmp_path, query=NULL_NAN_HISTORY)
    warm = _resolve(engine, run_id, cohort, GRID[:2], tmp_path, query=NULL_NAN_HISTORY)
    assert (cold.n_built, warm.n_hit) == (2, 2)

    for frame in (cold.frame, warm.frame):
        by_entity = {
            r["entity_id"]: r["value"]
            for r in frame.filter(pl.col("as_of_date") == GRID[0]).to_dicts()
        }
        assert by_entity[1] is None
        assert math.isnan(by_entity[2])
        assert by_entity[3] == 7.5
    assert warm.frame["value"].null_count() == cold.frame["value"].null_count() == 2
    assert warm.frame["value"].is_nan().sum() == cold.frame["value"].is_nan().sum() == 2

    history = TargetHistory(
        history_query=NULL_NAN_HISTORY, series_width=2, history_period="1 month"
    )
    first = _build(
        engine, run_id, cohort, labels, GRID[:2], tmp_path, target_history=history
    )
    Path(first.storage_uri).unlink()
    second = _build(
        engine, run_id, cohort, labels, GRID[:2], tmp_path, target_history=history
    )
    assert second.history_gaps == first.history_gaps


# ---------------------------------------------------------------- (f)–(g) failure, volatility


def test_a_failing_date_keeps_the_finished_dates(
    db_pool_greenfield, tmp_path, monkeypatch
):
    engine = db_pool_greenfield
    run_id, cohort, _ = _setup(engine)
    with engine.connection() as conn:
        conn.execute("create table ok_dates (d date)")
        conn.execute("insert into ok_dates values ('2014-01-01'), ('2014-02-01')")
    query = (
        "select customer_id as entity_id, date_trunc('month', order_date)::date as period,"
        " sum(amount) as value from orders where order_date < {as_of_date}"
        " and 1 / (select count(*) from ok_dates where d = {as_of_date}) = 1"
        " group by 1, 2"
    )
    cohort_cfg = _cohort_config(engine, cohort)
    ids = [history_slice_derivation(query, cohort_cfg, d, PINS).id for d in GRID[:3]]
    calls = _HistoryCalls(monkeypatch)

    with pytest.raises(Exception, match="division by zero"):
        _resolve(engine, run_id, cohort, GRID[:3], tmp_path, query=query)
    assert _statuses(engine, ids) == ["built", "built", "failed"]

    with engine.connection() as conn:
        conn.execute("insert into ok_dates values ('2014-03-01')")
    calls.dates.clear()
    again = _resolve(engine, run_id, cohort, GRID[:3], tmp_path, query=query)
    assert calls.dates == [GRID[2]]
    assert (again.n_hit, again.n_built) == (2, 1)
    assert _statuses(engine, ids) == ["built", "built", "built"]


def test_unpinned_source_reuses_within_the_run_only(
    db_pool_greenfield, tmp_path, monkeypatch
):
    engine = db_pool_greenfield
    run_1, cohort, _ = _setup(engine)
    with engine.connection() as conn:
        run_2 = str(
            conn.execute(
                "insert into triage.runs (experiment_hash, profile)"
                " values ('exp-matrix', 'local') returning run_id"
            ).fetchone()["run_id"]
        )
    pins = {"customers": "v1", "orders": None}
    calls = _HistoryCalls(monkeypatch)
    for run_id in (run_1, run_1, run_2):
        _resolve(engine, run_id, cohort, GRID[:2], tmp_path, pins=pins)
    assert calls.dates == [*GRID[:2], *GRID[:2]]  # once in run 1, again in run 2


# ---------------------------------------------------------------- (h) parents and identity


def test_parents_with_and_without_a_history_query(db_pool_greenfield, tmp_path):
    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)

    plain = _build(engine, run_id, cohort, labels, GRID[:2], tmp_path)
    assert plain.history_slice_artifact_ids == ()
    assert _parents(engine, plain.matrix_artifact_id) == {
        "cohort": [cohort],
        "feature_group": sorted(plain.feature_slice_artifact_ids),
        "labels": [labels],
    }
    with engine.connection() as conn:
        n_history = conn.execute(
            "select count(*) as n from triage.artifacts where kind = 'target_history'"
        ).fetchone()["n"]
    assert n_history == 0

    with_history = _build(
        engine, run_id, cohort, labels, GRID[:2], tmp_path, target_history=HISTORY
    )
    parents = _parents(engine, with_history.matrix_artifact_id)
    assert parents["target_history"] == sorted(with_history.history_slice_artifact_ids)
    assert len(parents["target_history"]) == 2

    # A cache hit reports the same slices and records their use.
    hit = _build(
        engine, run_id, cohort, labels, GRID[:2], tmp_path, target_history=HISTORY
    )
    assert hit.cache_hit
    assert hit.history_slice_artifact_ids == with_history.history_slice_artifact_ids
    with engine.connection() as conn:
        used = {
            r["artifact_id"]
            for r in conn.execute(
                "select artifact_id from triage.run_artifacts where run_id = %s",
                (run_id,),
            ).fetchall()
        }
    assert set(hit.history_slice_artifact_ids) <= used


def test_identity_leaves_out_the_grid_and_the_layout():
    cohort_cfg = {"query": "select 1", "as_of_dates": ["2014-01-01"]}
    d = GRID[0]
    base = history_slice_derivation(ORDERS_HISTORY, cohort_cfg, d, PINS)
    other_grid = history_slice_derivation(
        ORDERS_HISTORY, {**cohort_cfg, "as_of_dates": ["2015-01-01"]}, d, PINS
    )
    assert base.id == other_grid.id
    assert (
        history_slice_derivation(ORDERS_HISTORY + " ", cohort_cfg, d, PINS).id
        != base.id
    )
    assert (
        history_slice_derivation(ORDERS_HISTORY, cohort_cfg, GRID[1], PINS).id
        != base.id
    )
    assert (
        history_slice_derivation(
            ORDERS_HISTORY, cohort_cfg, d, {**PINS, "orders": "v2"}
        ).id
        != base.id
    )
