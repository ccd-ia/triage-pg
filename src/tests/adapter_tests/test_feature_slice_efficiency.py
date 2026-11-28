"""Deterministic efficiency test for feature slices (#105): pairs computed, no timings.

A wrapper on the runtime ``as_of_dates`` table counts the ``(as_of_date, entity)`` pairs
featurizer computes on every call. The old path ran featurizer over every date of every
matrix build; the counts below compare the new path against that sum, measured on the same
cohort.
"""

from __future__ import annotations

from datetime import date

import triage.adapters.matrix as matrix_mod
from tests.adapter_tests.test_feature_slice_reuse import (
    GRID,
    SPLITS,
    _build,
    _cohort,
    _labels,
    _setup,
)
from tests.adapter_tests.test_run_orchestration import (
    _experiment_config,
    _seed_source as _seed_orchestration_source,
)
from triage.adapters.imputation import ImputationPolicy
from triage.adapters.run import run_experiment
from triage.profiles.storage import LocalStorage


class _Pairs:
    """Counts the rows of ``pg_temp.as_of_dates`` every time featurizer's input is written."""

    def __init__(self, monkeypatch) -> None:
        self.counts: list[int] = []
        real = matrix_mod._materialize_as_of_dates_psycopg

        def wrapped(cur, as_of_dates, cohort_artifact_id):
            real(cur, as_of_dates, cohort_artifact_id)
            cur.execute("select count(*) as n from pg_temp.as_of_dates")
            row = cur.fetchone()
            self.counts.append(int(row["n"] if isinstance(row, dict) else row[0]))

        monkeypatch.setattr(matrix_mod, "_materialize_as_of_dates_psycopg", wrapped)

    @property
    def total(self) -> int:
        return sum(self.counts)


def _cohort_pairs(engine, cohort: str, dates: list[date]) -> int:
    with engine.connection() as conn:
        return conn.execute(
            "select count(*) as n from (select distinct as_of_date, entity_id"
            " from triage.cohorts where cohort_hash = %(h)s"
            " and as_of_date = any(%(d)s)) p",
            {"h": cohort, "d": dates},
        ).fetchone()["n"]


def test_one_run_computes_each_cohort_pair_once(
    db_pool_greenfield, tmp_path, monkeypatch
):
    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)
    pairs = _Pairs(monkeypatch)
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
    old_path = sum(
        _cohort_pairs(engine, cohort, a) + _cohort_pairs(engine, cohort, b)
        for a, b in SPLITS
    )
    unique = _cohort_pairs(engine, cohort, GRID)
    assert pairs.total == unique
    assert pairs.total < old_path

    # A label-query re-run and an imputation re-run compute nothing.
    before = pairs.total
    other_labels = _labels(
        engine,
        run_id,
        cohort,
        GRID,
        query="select entity_id, 1.0 as outcome from label_src"
        " where knowledge_date >= date {as_of_date}"
        " and knowledge_date < date {as_of_date} + {label_timespan}",
    )
    _build(engine, run_id, cohort, other_labels, GRID[:4], tmp_path)
    mean = ImputationPolicy.model_validate(
        {"all": {"type": "zero"}, "mean": {"type": "mean"}}
    )
    _build(engine, run_id, cohort, labels, GRID[:4], tmp_path, policy=mean)
    assert pairs.total == before

    # A grid change computes only the pairs of its new dates.
    new_dates = [date(2014, 1, 15), date(2014, 2, 15)]
    grid_b = [*GRID[:2], *new_dates]
    cohort_b = _cohort(engine, run_id, grid_b)
    labels_b = _labels(engine, run_id, cohort_b, grid_b)
    _build(engine, run_id, cohort_b, labels_b, grid_b, tmp_path)
    assert pairs.total - before == _cohort_pairs(engine, cohort_b, new_dates)


def test_feature_group_strategies_compute_no_more_pairs_than_all(
    db_pool_greenfield, tmp_path, monkeypatch
):
    """Subsets are column projections of one full matrix, so LOO/LOI add no featurizer work."""
    engine = db_pool_greenfield
    _seed_orchestration_source(engine)
    config = _experiment_config()
    config["feature_config"]["feature_groups"] = {
        "strategies": ["all", "leave-one-out", "leave-one-in"],
        "group_by": "source_entity",
    }
    pairs = _Pairs(monkeypatch)
    experiment = run_experiment(
        engine,
        config,
        storage=LocalStorage(),
        storage_root=str(tmp_path / "store"),
        random_seed=42,
    )
    assert experiment.num_runs > 1
    run = experiment.runs[0]
    cohort = run.cohort_artifact_id
    dates = sorted(
        {
            d
            for split in run.splits
            for matrix in (split.train_matrix, split.test_matrix)
            for d in _matrix_dates(engine, matrix.matrix_artifact_id)
        }
    )
    assert pairs.total == _cohort_pairs(engine, cohort, dates)


def _matrix_dates(engine, matrix_artifact_id: str) -> list[date]:
    with engine.connection() as conn:
        config = conn.execute(
            "select config from triage.artifacts where artifact_id = %(a)s",
            {"a": matrix_artifact_id},
        ).fetchone()["config"]
    return [date.fromisoformat(d) for d in config["as_of_dates"]]
