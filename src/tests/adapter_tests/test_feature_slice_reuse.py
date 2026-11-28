"""The three #105 cases end to end through ``build_matrix``, plus byte identity and equivalence.

1. A label change rebuilds the matrix without running featurizer.
2. An imputation change rebuilds the matrix without running featurizer.
3. The overlapping splits of one Experiment compute each date once.
4. A temporal-grid change computes only the dates no earlier grid computed.

A matrix built from fresh slices and one built from stored slices are byte-identical, and the
feature table the slices give equals what featurizer returned when it ran over all of a
matrix's dates at once with its own fit-free pass.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

import triage.adapters.matrix as matrix_mod
from tests.adapter_tests.test_matrix_assembler import (
    COHORT_QUERY,
    LABEL_QUERY,
    LABEL_TIMESPAN,
    ORDERS_HISTORY,
    _featurizer_config,
    _seed_lineage,
    _seed_source,
    _temporal_config,
)
from triage.adapters.cohort import build_cohort
from triage.adapters.feature_slices import resolve_slices, slice_derivation
from triage.adapters.imputation import ImputationPolicy
from triage.adapters.labels import build_labels
from triage.adapters.matrix import build_matrix
from triage.artifacts import get_artifact
from triage.profiles.storage import LocalStorage

# A DirtyDuck-shaped grid: 4 splits over 5 dates, expanding train windows.
GRID = [
    date(2014, 1, 1),
    date(2014, 2, 1),
    date(2014, 3, 1),
    date(2014, 4, 1),
    date(2014, 5, 1),
]
SPLITS = [(GRID[: i + 1], [GRID[i + 1]]) for i in range(4)]
PINS = {"customers": "v1", "orders": "v1", "label_src": "v1"}
POLICY = ImputationPolicy.model_validate({"all": {"type": "zero"}})

SURVIVAL_QUERY = (
    "select entity_id, (knowledge_date - date {as_of_date})::float"
    " as duration, outcome = 1 as event_observed from label_src"
    " where knowledge_date >= date {as_of_date}"
    " and knowledge_date < date {as_of_date} + {label_timespan}"
)


class _Calls:
    def __init__(self, monkeypatch) -> None:
        self.dates: list[list[date]] = []
        real = matrix_mod._run_featurizer

        def wrapped(db, cfg, as_of_dates, cohort_id, **kwargs):
            self.dates.append(sorted(as_of_dates))
            return real(db, cfg, as_of_dates, cohort_id, **kwargs)

        monkeypatch.setattr(matrix_mod, "_run_featurizer", wrapped)

    @property
    def n_dates(self) -> int:
        return sum(len(d) for d in self.dates)


def _cohort(engine, run_id, dates) -> str:
    return build_cohort(
        engine,
        run_id,
        cohort_query_template=COHORT_QUERY,
        as_of_dates=dates,
        config={"query": COHORT_QUERY},
        source_pins={"customers": "v1"},
    )


def _labels(engine, run_id, cohort, dates, query=LABEL_QUERY, problem="classification"):
    return build_labels(
        engine,
        run_id,
        cohort_artifact_id=cohort,
        label_query_template=query,
        as_of_dates=dates,
        label_timespans=[LABEL_TIMESPAN],
        problem_type=problem,
        config={"query": query},
        source_pins={"label_src": "v1"},
    )


def _build(
    engine, run_id, cohort, labels, dates, root, *, kind="train", train=None, **kw
):
    return build_matrix(
        engine,
        run_id,
        featurizer_config=kw.pop("featurizer_config", _featurizer_config()),
        cohort_artifact_id=cohort,
        labels_artifact_id=labels,
        temporal_config=_temporal_config(),
        imputation_policy=kw.pop("policy", POLICY),
        matrix_kind=kind,
        as_of_dates=dates,
        label_timespan=LABEL_TIMESPAN,
        storage=LocalStorage(),
        storage_root=str(root),
        train_matrix_artifact_id=train,
        source_pins=PINS,
        **kw,
    )


def _setup(engine, dates=GRID):
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    cohort = _cohort(engine, run_id, dates)
    return run_id, cohort, _labels(engine, run_id, cohort, dates)


def test_label_change_rebuilds_the_matrix_without_featurizer(
    db_pool_greenfield, tmp_path, monkeypatch
):
    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)
    first = _build(engine, run_id, cohort, labels, GRID[:3], tmp_path)
    calls = _Calls(monkeypatch)

    other_query = LABEL_QUERY + " and outcome >= 0"
    other_labels = _labels(engine, run_id, cohort, GRID, query=other_query)
    second = _build(engine, run_id, cohort, other_labels, GRID[:3], tmp_path)
    assert second.matrix_artifact_id != first.matrix_artifact_id
    assert not second.cache_hit
    assert calls.dates == []
    assert second.feature_slice_artifact_ids == first.feature_slice_artifact_ids


def test_imputation_change_rebuilds_the_matrix_without_featurizer(
    db_pool_greenfield, tmp_path, monkeypatch
):
    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)
    first = _build(engine, run_id, cohort, labels, GRID[:3], tmp_path)
    calls = _Calls(monkeypatch)
    mean = ImputationPolicy.model_validate(
        {"all": {"type": "zero"}, "mean": {"type": "mean"}}
    )
    second = _build(engine, run_id, cohort, labels, GRID[:3], tmp_path, policy=mean)
    assert second.matrix_artifact_id != first.matrix_artifact_id
    assert calls.dates == []


def test_overlapping_splits_compute_each_date_once(
    db_pool_greenfield, tmp_path, monkeypatch
):
    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)
    calls = _Calls(monkeypatch)
    for train_dates, test_dates in SPLITS:
        train = _build(engine, run_id, cohort, labels, train_dates, tmp_path)
        _build(
            engine,
            run_id,
            cohort,
            labels,
            test_dates,
            tmp_path,
            kind="test",
            train=train.matrix_artifact_id,
        )
    old_count = sum(len(a) + len(b) for a, b in SPLITS)
    assert old_count == 14
    assert calls.n_dates == 5
    assert sorted(d for ds in calls.dates for d in ds) == GRID


def test_grid_change_computes_only_new_dates(db_pool_greenfield, tmp_path, monkeypatch):
    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)
    _build(engine, run_id, cohort, labels, GRID[:3], tmp_path)

    shifted = [GRID[1], GRID[2], date(2014, 2, 15), date(2014, 3, 15)]
    cohort_b = _cohort(engine, run_id, shifted)
    assert cohort_b != cohort
    labels_b = _labels(engine, run_id, cohort_b, shifted)
    calls = _Calls(monkeypatch)
    _build(engine, run_id, cohort_b, labels_b, shifted, tmp_path)
    assert calls.dates == [[date(2014, 2, 15), date(2014, 3, 15)]]


def _problem_setup(engine, problem: str):
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    cohort = _cohort(engine, run_id, GRID)
    query = SURVIVAL_QUERY if problem == "survival" else LABEL_QUERY
    problem_type = "classification" if problem == "classification" else problem
    labels = _labels(engine, run_id, cohort, GRID, query=query, problem=problem_type)
    extra: dict[str, Any] = {}
    if problem == "regression":
        from triage.adapters.target_history import TargetHistory

        extra["target_history"] = TargetHistory(
            history_query=ORDERS_HISTORY,
            series_width=4,
            history_period="1 month",
            fill_missing_periods="zero",
        )
    return run_id, cohort, labels, extra


@pytest.mark.parametrize("problem", ["classification", "regression", "survival"])
def test_cold_and_cached_slices_give_byte_identical_matrices(
    db_pool_greenfield, tmp_path, monkeypatch, problem
):
    engine = db_pool_greenfield
    run_id, cohort, labels, extra = _problem_setup(engine, problem)
    calls = _Calls(monkeypatch)

    # Cold: three dates computed fresh, held in memory, never read back.
    cold = _build(engine, run_id, cohort, labels, GRID[1:4], tmp_path, **extra)
    cold_bytes = Path(cold.storage_uri).read_bytes()
    # The matrix file goes, its slices stay: the rebuild reads every slice from storage.
    Path(cold.storage_uri).unlink()
    warm = _build(engine, run_id, cohort, labels, GRID[1:4], tmp_path, **extra)
    assert warm.matrix_artifact_id == cold.matrix_artifact_id
    assert not warm.cache_hit
    assert Path(warm.storage_uri).read_bytes() == cold_bytes
    assert calls.n_dates == 3

    # Partial: two cached dates and one fresh one. Rows are in key order whatever hit.
    partial = _build(engine, run_id, cohort, labels, GRID[2:5], tmp_path, **extra)
    assert calls.dates[-1] == [GRID[4]]
    frame = pq.read_table(partial.storage_uri)
    keys = frame.select(["as_of_date", "entity_id"]).to_pylist()
    assert keys == sorted(keys, key=lambda r: (r["as_of_date"], r["entity_id"]))


def test_slices_equal_one_featurizer_run_over_all_dates(db_pool_greenfield, tmp_path):
    """The new path's feature table equals the old to_arrow(impute=True) over the same pairs."""
    from featurizer.imputation import impute_arrow

    engine = db_pool_greenfield
    run_id, cohort, _ = _setup(engine)
    cfg = _featurizer_config()
    cohort_row = get_artifact(engine, cohort)
    assert cohort_row is not None
    cohort_cfg = dict(cohort_row["config"])
    storage, root = LocalStorage(), str(tmp_path / "s")

    def resolve(dates):
        return resolve_slices(
            engine,
            run_id,
            {d: slice_derivation(cfg, cohort_cfg, d, PINS) for d in dates},
            featurizer_config=cfg,
            cohort_config=cohort_cfg,
            cohort_artifact_id=cohort,
            source_pins=PINS,
            storage=storage,
            storage_root=root,
            run_featurizer=lambda *a, **k: matrix_mod._run_featurizer(*a, **k),
            target_id_of=matrix_mod._target_id_column,
        )

    # Two dates stored by an earlier resolve, then a resolve over all five.
    resolve(GRID[1:3])
    slices = resolve(GRID)
    new = impute_arrow(slices.table, key_columns=("as_of_date", slices.target_id_col))
    old, target_id = matrix_mod._run_featurizer(engine, cfg, GRID, cohort, impute=True)

    keys = [("as_of_date", "ascending"), (target_id, "ascending")]
    assert new.column_names == old.column_names
    assert new.sort_by(keys).equals(old.sort_by(keys))
