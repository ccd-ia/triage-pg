"""Greenfield run orchestration end-to-end (ADR-0012, ADR-0014).

Seeds tiny, split-stable synthetic source data, then drives the WHOLE pipeline through one
:func:`triage.adapters.run.run_experiment` call — experiment/run rows, source pinning,
timechop splits, one cohort + one labels over the union of split dates, per-split train+test
matrices, and a grid × split of models scored + evaluated.
"""

import json
import os
from datetime import date
from typing import Any

import polars as pl
import pytest

from triage.adapters.feature_groups import mix_strategies, partition_features
from triage.adapters.run import (
    BaselinePreflightError,
    experiment_hash_for,
    run_experiment,
)
from triage.profiles.storage import LocalStorage

PROBLEM_TYPE = "classification"
LABEL_TIMESPAN = "6 months"
CLASS_PATH = "sklearn.tree.DecisionTreeClassifier"

# A small temporal config -> 3 splits over distinct as_of_dates
# {2013-01-01, 2013-07-01, 2014-01-01, 2014-07-01} (probed from timechop).
TEMPORAL_CONFIG = {
    "feature_start_time": "2013-01-01",
    "feature_end_time": "2015-01-01",
    "label_start_time": "2013-01-01",
    "label_end_time": "2015-01-01",
    "model_update_frequency": "6 months",
    "training_as_of_date_frequencies": "6 months",
    "test_as_of_date_frequencies": "6 months",
    "max_training_histories": "6 months",
    "test_durations": "0 days",
    "label_timespans": LABEL_TIMESPAN,
}

COHORT_QUERY = (
    "select customer_id as entity_id from customers where {as_of_date} is not null"
)
# Outcome read from a labels source in the [as_of, as_of + span) window.
LABEL_QUERY = (
    "select entity_id, outcome from label_src"
    " where knowledge_date >= date {as_of_date}"
    " and knowledge_date < date {as_of_date} + {label_timespan}"
)

# Six customers; the COUNT of (pre-as_of) orders separates the classes perfectly and is the
# SAME at every as_of_date because all orders are dated before the earliest split date — a
# clean, split-stable signal a DecisionTree learns identically across all splits.
_CUSTOMERS = [1, 2, 3, 4, 5, 6]
_ORDERS = [
    (101, 1, "2012-01-01", 50.0),
    (102, 1, "2012-02-01", 50.0),
    (103, 1, "2012-03-01", 50.0),  # customer 1: 3 orders -> positive
    (104, 2, "2012-01-01", 40.0),
    (105, 2, "2012-02-01", 40.0),  # customer 2: 2 orders -> positive
    (106, 3, "2012-01-01", 30.0),
    (107, 3, "2012-02-01", 30.0),  # customer 3: 2 orders -> positive
    (108, 4, "2012-01-01", 20.0),  # customer 4: 1 order  -> negative
    (109, 5, "2012-01-01", 10.0),  # customer 5: 1 order  -> negative
    # customer 6: 0 orders -> negative
]
_LABELS = {1: 1.0, 2: 1.0, 3: 1.0, 4: 0.0, 5: 0.0, 6: 0.0}
# The label windows start at each distinct as_of_date; a label row must land in every window.
_AS_OF_MONTHS = ["2013-01-01", "2013-07-01", "2014-01-01", "2014-07-01"]


def _featurizer_config() -> dict[str, Any]:
    """customers (target) ⋈ orders. COUNT/SUM/MEAN of orders.amount is the signal."""
    return {
        "target": "customers",
        "max_depth": 2,
        "intervals": ["P3650D"],
        "aggregations": ["count", "sum", "mean"],
        "transformations": ["identity"],
        "entities": [
            {
                "alias": "customers",
                "id": "customer_id",
                "table": "customers",
                "temporal_ix": "signup_date",
                "variables": {"age": {"type": "numeric"}},
            },
            {
                "alias": "orders",
                "id": "order_id",
                "table": "orders",
                "temporal_ix": "order_date",
                "variables": {"amount": {"type": "numeric"}},
            },
        ],
        "relationships": [
            {
                "parent": {"entity": "customers", "key": "customer_id"},
                "child": {"entity": "orders", "key": "customer_id"},
                "temporal": {"mode": "as_of", "child_time": "order_date"},
            }
        ],
    }


def _experiment_config() -> dict[str, Any]:
    return {
        "problem_type": PROBLEM_TYPE,
        "temporal_config": TEMPORAL_CONFIG,
        "cohort_config": {"query": COHORT_QUERY},
        "label_config": {"query": LABEL_QUERY},
        "feature_config": _featurizer_config(),
        "imputation_config": {"all": {"type": "zero"}, "mean": {"type": "mean"}},
        "grid_config": {CLASS_PATH: {"max_depth": [3]}},
        "sources": [
            {"name": "customers", "relation": "customers", "version_label": "v1"},
            {
                "name": "orders",
                "relation": "orders",
                "knowledge_date_column": "order_date",
                "version_label": "v1",
            },
            {
                "name": "label_src",
                "relation": "label_src",
                "knowledge_date_column": "knowledge_date",
                "version_label": "v1",
            },
        ],
    }


def _seed_source(engine) -> None:
    with engine.connection() as conn:
        conn.execute(
            "create table customers (customer_id bigint primary key, signup_date date, age int)"
        )
        conn.execute(
            "insert into customers (customer_id, signup_date, age)"
            " select g, date '2010-01-01', 30 + g from unnest(%(ids)s) as g",
            {"ids": _CUSTOMERS},
        )
        conn.execute(
            "create table orders"
            " (order_id bigint primary key, customer_id bigint,"
            "  order_date date, amount double precision)"
        )
        for order_id, customer_id, order_date, amount in _ORDERS:
            conn.execute(
                "insert into orders (order_id, customer_id, order_date, amount)"
                " values (%(oid)s, %(cid)s, cast(%(od)s as date), %(amt)s)",
                {"oid": order_id, "cid": customer_id, "od": order_date, "amt": amount},
            )
        conn.execute(
            "create table label_src (entity_id bigint, knowledge_date date, outcome double precision)"
        )
        # One label per customer per label window (each window starts at an as_of_date).
        for as_of in _AS_OF_MONTHS:
            year, month, _ = as_of.split("-")
            kd = f"{year}-{month}-15"  # mid-window: inside [as_of, as_of + 6 months)
            for customer_id, outcome in _LABELS.items():
                conn.execute(
                    "insert into label_src (entity_id, knowledge_date, outcome)"
                    " values (%(eid)s, cast(%(kd)s as date), %(out)s)",
                    {"eid": customer_id, "kd": kd, "out": outcome},
                )


def test_experiment_hash_is_the_problem_only():
    """ADR-0022: identity is the PROBLEM (cohort+label+temporal+problem_type). name/description,
    a source's role/description, the source version_label, the feature/grid config — all of these
    are run-level (the attempt / the data snapshot) and must NOT change the experiment. A change
    to the cohort/label/temporal IS a different experiment.
    """
    base = {
        "problem_type": "classification",
        "cohort_config": {"query": "select 1 as entity_id"},
        "label_config": {"query": "select 1 as entity_id, 1 as outcome"},
        "temporal_config": {"test_durations": "6month"},
        "sources": [{"name": "s", "relation": "x.y", "version_label": "v1"}],
        "grid_config": {"sklearn.tree.DecisionTreeClassifier": {"max_depth": [3]}},
    }
    # name/description, source role/description, a DIFFERENT data version, and a different grid
    # are all run-level — same problem, same experiment.
    decorated = {
        **base,
        "name": "Pretty Name",
        "description": "a human description",
        "sources": [
            {
                "name": "s",
                "relation": "x.y",
                "version_label": "v2",  # newer data snapshot -> still the same problem (a new run)
                "role": "entity",
                "description": "the entity source",
            }
        ],
        "grid_config": {
            "sklearn.ensemble.RandomForestClassifier": {"n_estimators": [100]}
        },
    }
    assert experiment_hash_for(base) == experiment_hash_for(decorated)
    # a change to the PROBLEM (the cohort) IS a different experiment
    changed = {**base, "cohort_config": {"query": "select 2 as entity_id"}}
    assert experiment_hash_for(base) != experiment_hash_for(changed)


def test_run_experiment_end_to_end(db_pool_greenfield, tmp_path):
    engine = db_pool_greenfield
    _seed_source(engine)
    storage = str(tmp_path / "store")
    config = _experiment_config()

    experiment = run_experiment(
        engine, config, storage=LocalStorage(), storage_root=storage, random_seed=42
    )
    # No feature groups -> exactly one run; the rest of this test is run-scoped. (RunResult
    # carries experiment_hash / cohort / labels / counts too, so result.* below is unchanged.)
    assert experiment.num_runs == 1
    result = experiment.runs[0]

    # ---- lineage: experiment + run rows, run completed
    assert result.experiment_hash == experiment_hash_for(config)
    with engine.connection() as conn:
        exp = conn.execute(
            "select problem_type from triage.experiments where experiment_hash = %(h)s",
            {"h": result.experiment_hash},
        ).fetchone()
        run = conn.execute(
            "select status, profile, random_seed, finished_at from triage.runs where run_id = %(r)s",
            {"r": result.run_id},
        ).fetchone()
    assert exp["problem_type"] == PROBLEM_TYPE
    assert run["status"] == "completed"
    assert run["profile"] == "local"
    assert run["random_seed"] == 42
    assert run["finished_at"] is not None

    # ---- run_source_pins: one per declared source, each pinned to v1
    with engine.connection() as conn:
        pins = {
            r["source_name"]: r["version_label"]
            for r in conn.execute(
                "select source_name, version_label from triage.run_source_pins where run_id = %(r)s",
                {"r": result.run_id},
            ).fetchall()
        }
    assert pins == {"customers": "v1", "orders": "v1", "label_src": "v1"}
    # the frozen pins returned in the result match what was recorded
    assert result.source_pins == pins

    # ---- splits built (3 splits, each with a train + test matrix)
    assert len(result.splits) == 3
    for split in result.splits:
        assert split.train_matrix.matrix_artifact_id
        assert split.test_matrix.matrix_artifact_id
        assert os.path.exists(split.train_matrix.storage_uri)
        assert os.path.exists(split.test_matrix.storage_uri)

    # ---- runs.plan telemetry populated (ADR-0021) + surfaced by triage.run_summary
    with engine.connection() as conn:
        plan = conn.execute(
            "select plan from triage.runs where run_id = %(r)s", {"r": result.run_id}
        ).fetchone()["plan"]
    assert plan is not None
    assert plan["n_splits"] == len(result.splits)
    assert plan["n_matrices"] == 2 * len(result.splits)
    assert plan["n_models"] == result.num_models
    assert plan["n_features"] == result.splits[0].train_matrix.num_features
    assert plan["estimator_types"]  # non-empty list of class paths
    assert "featurizer" in plan["engine_versions"]
    with engine.connection() as conn:
        summary = conn.execute(
            "select status, problem_type, plan from triage.run_summary"
            " where run_id = %(r)s",
            {"r": result.run_id},
        ).fetchone()
    assert summary["status"] == "completed"
    assert summary["plan"]["n_models"] == result.num_models

    # ---- the artifact DAG
    def parents_of(artifact_id):
        with engine.connection() as conn:
            return {
                r["parent_id"]
                for r in conn.execute(
                    "select parent_id from triage.artifact_inputs where artifact_id = %(a)s",
                    {"a": artifact_id},
                ).fetchall()
            }

    def status_of(artifact_id):
        with engine.connection() as conn:
            return conn.execute(
                "select status from triage.artifacts where artifact_id = %(a)s",
                {"a": artifact_id},
            ).fetchone()["status"]

    # cohort is a DAG root (no parents); labels' single parent is the cohort
    assert parents_of(result.cohort_artifact_id) == set()
    assert parents_of(result.labels_artifact_id) == {result.cohort_artifact_id}
    assert status_of(result.cohort_artifact_id) == "built"
    assert status_of(result.labels_artifact_id) == "built"

    first_split = result.splits[0]
    train_mx = first_split.train_matrix
    test_mx = first_split.test_matrix
    # feature slices are roots: no cohort edge
    for slice_id in train_mx.feature_slice_artifact_ids:
        assert parents_of(slice_id) == set()
    # train matrix parents: one slice per date, cohort, labels
    assert parents_of(train_mx.matrix_artifact_id) == {
        *train_mx.feature_slice_artifact_ids,
        result.cohort_artifact_id,
        result.labels_artifact_id,
    }
    # test matrix additionally carries the train matrix (the leakage-boundary edge)
    assert train_mx.matrix_artifact_id in parents_of(test_mx.matrix_artifact_id)
    # every model's single parent is its split's train matrix
    for split in result.splits:
        for model_artifact_id in split.model_artifact_ids:
            assert parents_of(model_artifact_id) == {
                split.train_matrix.matrix_artifact_id
            }
            assert status_of(model_artifact_id) == "built"

    # all artifacts built (no failed/building nodes)
    with engine.connection() as conn:
        not_built = conn.execute(
            "select count(*) as n from triage.artifacts where status <> 'built'"
        ).fetchone()["n"]
    assert not_built == 0

    # ---- triage.matrices: 2 per split (train + test), parquet, files on disk
    with engine.connection() as conn:
        mx_rows = conn.execute(
            "select matrix_kind, storage_format, storage_uri, num_entities from triage.matrices"
        ).fetchall()
    assert len(mx_rows) == 6  # 3 splits × (train + test)
    assert all(r["storage_format"] == "parquet" for r in mx_rows)
    assert all(os.path.exists(r["storage_uri"]) for r in mx_rows)
    assert all(r["num_entities"] > 0 for r in mx_rows)

    # ---- models + model_groups: one model per split (same family) -> one shared group
    with engine.connection() as conn:
        n_models = conn.execute("select count(*) as n from triage.models").fetchone()[
            "n"
        ]
        n_groups = conn.execute(
            "select count(*) as n from triage.model_groups"
        ).fetchone()["n"]
    assert n_models == 3  # one DecisionTree per split
    assert (
        n_groups == 1
    )  # same estimator + hyperparams + feature list -> one group across splits
    assert result.num_models == 3

    # ---- predictions: append-only test-split rows referencing the test matrix_uuid
    with engine.connection() as conn:
        pred_rows = conn.execute("select split_kind from triage.predictions").fetchall()
    # 6 entities per test matrix × 3 splits
    assert len(pred_rows) == 18
    assert result.num_predictions == 18
    assert all(r["split_kind"] == "test" for r in pred_rows)

    # ---- evaluations: rows with sane values (perfect separation -> AUC == 1.0)
    with engine.connection() as conn:
        n_evals = conn.execute(
            "select count(*) as n from triage.evaluations"
        ).fetchone()["n"]
        auc_values = [
            r["value"]
            for r in conn.execute(
                "select value from triage.evaluations where metric = 'auc_roc'"
            ).fetchall()
        ]
    assert n_evals > 0
    assert result.num_evaluations == n_evals
    assert auc_values  # at least one AUC computed
    assert all(v == pytest.approx(1.0) for v in auc_values)


def test_run_experiment_cache_reuse_on_rerun(db_pool_greenfield, tmp_path):
    """A second identical run reuses every artifact: no new artifact/matrix/model rows."""
    engine = db_pool_greenfield
    _seed_source(engine)
    storage = str(tmp_path / "store")
    config = _experiment_config()

    first = run_experiment(
        engine, config, storage=LocalStorage(), storage_root=storage, random_seed=42
    ).runs[0]

    def counts():
        with engine.connection() as conn:
            return {
                "artifacts": conn.execute(
                    "select count(*) as n from triage.artifacts"
                ).fetchone()["n"],
                "matrices": conn.execute(
                    "select count(*) as n from triage.matrices"
                ).fetchone()["n"],
                "models": conn.execute(
                    "select count(*) as n from triage.models"
                ).fetchone()["n"],
                "model_groups": conn.execute(
                    "select count(*) as n from triage.model_groups"
                ).fetchone()["n"],
            }

    after_first = counts()

    second = run_experiment(
        engine, config, storage=LocalStorage(), storage_root=storage, random_seed=42
    ).runs[0]
    after_second = counts()

    # same experiment hash (same config) — a re-run reuses the experiment row
    assert second.experiment_hash == first.experiment_hash
    # but a NEW run row each time
    assert second.run_id != first.run_id

    # the cache worked across runs: no duplicate artifact / matrix / model / group rows
    assert after_second == after_first

    # the SAME artifact ids were reused (cohort, labels, and every split's matrices/models)
    assert second.cohort_artifact_id == first.cohort_artifact_id
    assert second.labels_artifact_id == first.labels_artifact_id
    for s1, s2 in zip(first.splits, second.splits, strict=True):
        assert s2.train_matrix.matrix_artifact_id == s1.train_matrix.matrix_artifact_id
        assert s2.test_matrix.matrix_artifact_id == s1.test_matrix.matrix_artifact_id
        assert s2.model_artifact_ids == s1.model_artifact_ids
        # cache hits flagged on the reused matrices
        assert s2.train_matrix.cache_hit is True
        assert s2.test_matrix.cache_hit is True

    # the second run still recorded its own source pins + used the same artifacts
    with engine.connection() as conn:
        n_run_pins = conn.execute(
            "select count(*) as n from triage.run_source_pins where run_id = %(r)s",
            {"r": second.run_id},
        ).fetchone()["n"]
        # both runs are GC roots for the shared artifacts (run_artifacts usage edges)
        n_usage = conn.execute(
            "select count(*) as n from triage.run_artifacts where run_id = %(r)s",
            {"r": second.run_id},
        ).fetchone()["n"]
    assert n_run_pins == 3
    assert (
        n_usage > 0
    )  # the second run recorded usage edges even though everything cache-hit


def test_run_experiment_emits_live_progress(db_pool_greenfield, tmp_path):
    """A full run streams run/started, …/built (cohort, labels, matrix, model),
    evaluation/completed, and run/completed on the ``run_progress`` channel
    (read-dashboard-spec §4). A held listener accumulates the NOTIFYs fired on
    each builder's COMMIT; we drain and assert the expected (kind, status) set."""
    engine = db_pool_greenfield
    _seed_source(engine)
    storage = str(tmp_path / "store")
    config = _experiment_config()

    listener = engine.getconn()
    listener.execute("listen run_progress")
    listener.commit()
    try:
        result = run_experiment(
            engine,
            config,
            storage=LocalStorage(),
            storage_root=storage,
            random_seed=42,
        ).runs[0]
        # Drain generously; the run emits well over a dozen NOTIFYs. Bounded by
        # timeout so a missing terminal event surfaces as a failure, not a hang.
        payloads = [
            json.loads(note.payload)
            for note in listener.notifies(timeout=10.0, stop_after=200)
        ]
    finally:
        engine.putconn(listener)

    # every payload is the documented contract shape, all for THIS run
    for p in payloads:
        assert set(p) == {"run_id", "kind", "status"}
        assert p["run_id"] == result.run_id

    seen = {(p["kind"], p["status"]) for p in payloads}
    # run lifecycle: started then completed
    assert ("run", "started") in seen
    assert ("run", "completed") in seen
    # each builder reported 'building' then 'built'
    for kind in ("cohort", "labels", "feature_group", "matrix", "model"):
        assert (kind, "building") in seen, kind
        assert (kind, "built") in seen, kind
    # evaluation landed
    assert ("evaluation", "completed") in seen
    # nothing failed in a clean run
    assert not any(status == "failed" for _, status in seen)


def test_feature_group_fanout_runs_share_one_experiment(db_pool_greenfield, tmp_path):
    """ADR-0023: feature-group strategies fan one experiment out into N runs (one per feature
    subset), all sharing the experiment hash, cohort, and labels. The orchestrator's runs must
    equal the mixer's subsets over the REAL featurizer columns; each leave-one-in run trains on a
    strict subset of the 'all' run's features (distinct model feature_list)."""
    engine = db_pool_greenfield
    _seed_source(engine)
    storage = str(tmp_path / "store")

    config = _experiment_config()
    # customers (target, age) + orders (aggregations) -> 2 source-entity groups.
    config["feature_config"]["feature_groups"] = {
        "strategies": ["all", "leave-one-in"],
        "group_by": "source_entity",
    }

    experiment = run_experiment(
        engine, config, storage=LocalStorage(), storage_root=storage, random_seed=42
    )

    # one experiment (the problem), many runs (the attempts) — all share the hash. Feature groups
    # live in feature_config, which is NOT part of identity (ADR-0022), so the hash is unchanged.
    assert experiment.experiment_hash == experiment_hash_for(config)
    assert all(r.experiment_hash == experiment.experiment_hash for r in experiment.runs)

    # The fan-out equals the mixer's subsets over the ACTUAL produced columns.
    all_run = next(r for r in experiment.runs if r.feature_group == "all")
    full_feats = list(all_run.splits[0].train_matrix.feature_names)
    aliases = [e["alias"] for e in _featurizer_config()["entities"]]
    # bare 'age' (target direct var) -> the target group, mirroring the orchestrator.
    groups = partition_features(
        full_feats, aliases, target_alias=_featurizer_config()["target"]
    )
    assert len(groups) >= 2, (
        f"expected ≥2 source-entity groups, got {list(groups)} from {full_feats}"
    )
    expected = mix_strategies(groups, ["all", "leave-one-in"])
    assert experiment.num_runs == len(expected)
    assert {r.feature_group for r in experiment.runs} == {s.label for s in expected}

    # DB: N run rows under the ONE experiment.
    with engine.connection() as conn:
        n_runs = conn.execute(
            "select count(*) as n from triage.runs where experiment_hash = %(h)s",
            {"h": experiment.experiment_hash},
        ).fetchone()["n"]
    assert n_runs == experiment.num_runs

    # Each leave-one-in run trains on a STRICT subset of the all-features run.
    for run in experiment.runs:
        if run.feature_group == "all":
            continue
        sub = set(run.splits[0].train_matrix.feature_names)
        assert sub < set(full_feats), f"{run.feature_group} not a strict subset"
        # the projected matrices reuse the SAME parquet as the full run (no re-featurize)
        assert (
            run.splits[0].train_matrix.storage_uri
            == all_run.splits[0].train_matrix.storage_uri
        )


# ---------------------------------------------------------------------------
# The baseline pre-flight: refuse before building, never after
# ---------------------------------------------------------------------------

_PINNED = "COUNT(orders.order_id)"
_RANKER = "triage.component.catwalk.baselines.rankers.BaselineRankMultiFeature"


def _baseline_grid(feature: str = _PINNED) -> dict[str, Any]:
    """A grid holding one name-pinned baseline alongside the ordinary estimator."""
    return {
        CLASS_PATH: {"max_depth": [3]},
        _RANKER: {"rules": [[{"feature": feature, "low_value_high_score": False}]]},
    }


def test_run_refuses_a_baseline_the_fanout_would_break(db_pool_greenfield, tmp_path):
    """The 2026-08-16 live failure, refused before a single artifact exists.

    A ``leave-one-in`` sweep produces a run holding only the ``customers`` group, which does
    not carry the column the baseline ranks on — so that run would raise
    ``BaselineFeatureNotInMatrix`` *after* its matrices were built. The point of refusing here
    is that the other runs are not half-completed first: the fix is a one-line config edit,
    and the user should get all the runs, not two of three plus a traceback.
    """
    engine = db_pool_greenfield
    _seed_source(engine)

    config = _experiment_config()
    config["grid_config"] = _baseline_grid()
    config["feature_config"]["feature_groups"] = {
        "strategies": ["all", "leave-one-in"],
        "group_by": "source_entity",
    }

    with pytest.raises(BaselinePreflightError) as excinfo:
        run_experiment(
            engine,
            config,
            storage=LocalStorage(),
            storage_root=str(tmp_path / "store"),
            random_seed=42,
        )

    message = str(excinfo.value)
    assert _PINNED in message
    assert "leave-one-in:customers" in message
    assert (
        "analyze-config" in message
    )  # points at the command that shows the whole fan-out

    # Nothing was built — that is the entire value of failing here rather than mid-training.
    with engine.connection() as conn:
        for table in ("experiments", "runs", "cohorts", "labels", "matrices", "models"):
            n = conn.execute(f"select count(*) as n from triage.{table}").fetchone()[
                "n"
            ]
            assert n == 0, f"triage.{table} was written before the refusal"


def test_run_accepts_a_pinned_baseline_when_no_run_drops_it(
    db_pool_greenfield, tmp_path
):
    """The safety property: the guard must not refuse a config that would have worked.

    Same baseline, same pinned column — but with no fan-out every run carries every column,
    so the experiment runs to completion. A guard that fires here would be worse than the bug
    it prevents.
    """
    engine = db_pool_greenfield
    _seed_source(engine)

    config = _experiment_config()
    config["grid_config"] = _baseline_grid()

    experiment = run_experiment(
        engine,
        config,
        storage=LocalStorage(),
        storage_root=str(tmp_path / "store"),
        random_seed=42,
    )

    assert experiment.num_models > 0
    assert experiment.num_predictions > 0


def test_run_refuses_a_baseline_pinned_to_a_column_that_does_not_exist(
    db_pool_greenfield, tmp_path
):
    """A misspelled feature name is a different defect, and says so.

    Not "narrow the strategies" — no strategy would help; feature_config never produces the
    column. Reported once for the whole experiment rather than once per run.
    """
    engine = db_pool_greenfield
    _seed_source(engine)

    config = _experiment_config()
    config["grid_config"] = _baseline_grid("COUNT(orders.does_not_exist)")

    with pytest.raises(BaselinePreflightError) as excinfo:
        run_experiment(
            engine,
            config,
            storage=LocalStorage(),
            storage_root=str(tmp_path / "store"),
            random_seed=42,
        )

    message = str(excinfo.value)
    assert "does not produce" in message
    assert message.count("COUNT(orders.does_not_exist)") == 1


def test_run_keeps_an_always_group_in_every_run_of_the_fanout(
    db_pool_greenfield, tmp_path
):
    """#98: the pinned baseline and a leave-one-out ablation run from one config.

    ``orders`` holds the column the baseline ranks on. Listed in ``always``, it is never the
    group left out, so no run loses the column and nothing is refused.
    """
    engine = db_pool_greenfield
    _seed_source(engine)

    config = _experiment_config()
    config["grid_config"] = _baseline_grid()
    config["feature_config"]["feature_groups"] = {
        "strategies": ["all", "leave-one-out"],
        "group_by": "source_entity",
        "always": ["orders"],
    }

    experiment = run_experiment(
        engine,
        config,
        storage=LocalStorage(),
        storage_root=str(tmp_path / "store"),
        random_seed=42,
    )

    assert [run.feature_group for run in experiment.runs] == [
        "all",
        "leave-one-out:customers",
    ]
    for run in experiment.runs:
        assert _PINNED in run.splits[0].train_matrix.feature_names
    assert experiment.num_predictions > 0


@pytest.mark.parametrize(
    ("feature_groups", "message"),
    [
        (
            {"strategies": ["all", "leave-one-out"], "always": ["nope"]},
            "feature_groups.always",
        ),
        ({"strategies": ["leave-one-uot"]}, "unknown feature-group strategy"),
    ],
)
def test_run_refuses_a_fanout_it_cannot_resolve_before_anything_is_built(
    db_pool_greenfield, tmp_path, feature_groups, message
):
    """A fan-out error stops the run in the fail-fast block, not after the matrices.

    The fan-out is resolved from the feature manifest, which needs no database, so a group
    name or a strategy that does not exist is known before the cohort is built.
    """
    engine = db_pool_greenfield
    _seed_source(engine)

    config = _experiment_config()
    config["feature_config"]["feature_groups"] = {
        "group_by": "source_entity",
        **feature_groups,
    }

    with pytest.raises(ValueError, match=message):
        run_experiment(
            engine,
            config,
            storage=LocalStorage(),
            storage_root=str(tmp_path / "store"),
            random_seed=42,
        )

    with engine.connection() as conn:
        for table in ("experiments", "runs", "cohorts", "labels", "matrices", "models"):
            n = conn.execute(f"select count(*) as n from triage.{table}").fetchone()[
                "n"
            ]
            assert n == 0, f"triage.{table} was written before the refusal"


@pytest.mark.parametrize(
    ("block", "key"),
    [
        ("label_config", "include_missing_label_in_train_as"),  # a typo of the DSSG key
        ("cohort_config", "filepath"),  # a DSSG key triage-pg never read
    ],
)
def test_run_refuses_an_unknown_problem_key_before_anything_is_built(
    db_pool_greenfield, tmp_path, block, key
):
    """#21: an unknown key in a problem block moved identity and did nothing else."""
    engine = db_pool_greenfield
    _seed_source(engine)
    config = _experiment_config()
    config[block] = {**config[block], key: False}

    with pytest.raises(ValueError, match=f"unknown key '{key}'"):
        run_experiment(
            engine,
            config,
            storage=LocalStorage(),
            storage_root=str(tmp_path / "store"),
            random_seed=42,
        )

    with engine.connection() as conn:
        for table in ("experiments", "runs", "cohorts", "labels", "matrices"):
            n = conn.execute(f"select count(*) as n from triage.{table}").fetchone()[
                "n"
            ]
            assert n == 0, f"triage.{table} was written before the refusal"


@pytest.mark.parametrize(
    ("key", "query", "name"),
    [
        ("cohort_config", COHORT_QUERY, "cohort_config.query"),
        ("label_config", LABEL_QUERY, "label_config.query"),
        ("history_query", None, "history_query"),
    ],
    ids=["cohort", "label", "history"],
)
def test_run_refuses_a_statement_separator_before_anything_is_built(
    db_pool_greenfield, tmp_path, key, query, name
):
    """#110: the label and history templates were checked only when their builders ran,
    after the cohort (and the labels) had been built — 6 minutes into a partner run."""
    engine = db_pool_greenfield
    _seed_source(engine)
    config = _experiment_config()
    if key == "history_query":
        config["history_query"] = _SPARSE_HISTORY + "\n; delete from orders"
        config["history_period"] = "1 month"
    else:
        config[key] = {"query": query + "\n; delete from customers"}

    with pytest.raises(ValueError, match=f"{name} must be a single SELECT .* line 2 "):
        run_experiment(
            engine,
            config,
            storage=LocalStorage(),
            storage_root=str(tmp_path / "store"),
            random_seed=42,
        )

    with engine.connection() as conn:
        for table in ("experiments", "runs", "cohorts", "labels", "matrices"):
            n = conn.execute(f"select count(*) as n from triage.{table}").fetchone()[
                "n"
            ]
            assert n == 0, f"triage.{table} was written before the refusal"


def test_a_history_query_separator_is_refused_by_the_config_check_before_any_build(
    db_pool_greenfield, tmp_path, monkeypatch
):
    """#110: the refusal comes from target_history_config_errors, in the fail-fast block —
    not from a builder, and not from validate_history_query after it."""
    import triage.adapters.run as run_module

    def _not_reached(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("reached past the config check")

    for name in ("build_cohort", "build_labels", "validate_history_query"):
        monkeypatch.setattr(run_module, name, _not_reached)
    engine = db_pool_greenfield
    _seed_source(engine)
    config = _experiment_config()
    config["history_query"] = _SPARSE_HISTORY + "\n; delete from orders"
    config["history_period"] = "1 month"

    dry_run = run_module.validate_experiment_config(config)
    assert [e["path"] for e in dry_run["errors"]] == ["history_query"]

    with pytest.raises(
        ValueError, match="history_query must be a single SELECT .* line 2 "
    ):
        run_experiment(
            engine,
            config,
            storage=LocalStorage(),
            storage_root=str(tmp_path / "store"),
            random_seed=42,
        )
    with engine.connection() as conn:
        n = conn.execute("select count(*) as n from triage.experiments").fetchone()["n"]
    assert n == 0


def test_the_train_label_fill_moves_only_what_it_changes(db_pool_greenfield, tmp_path):
    """#21: include_missing_labels_in_train_as is a training choice. The labels rows are the
    same either way, so the labels id must not move; the train matrices differ, and so does
    the experiment (model groups do not hash the training target, so a shared experiment would
    mix the two in audition). A test matrix's id chains over its train parent (ADR-0009), so it
    moves too — but its rows, unlabeled NULLs included, are identical. Retrain reproduces the
    fill."""
    from triage.adapters.lineage import reconstruct_model_lineage
    from triage.adapters.retrain import retrain

    engine = db_pool_greenfield
    _seed_source(engine)
    with (
        engine.connection() as conn
    ):  # two never-labeled customers, one of each class left
        conn.execute("delete from label_src where entity_id in (3, 6)")
    storage = str(tmp_path / "store")

    def run(config):
        return run_experiment(
            engine,
            config,
            storage=LocalStorage(),
            storage_root=storage,
            random_seed=42,
        )

    plain = run(_experiment_config())
    filled_config = _experiment_config()
    filled_config["label_config"] = {
        **filled_config["label_config"],
        "include_missing_labels_in_train_as": False,
    }
    filled = run(filled_config)

    assert filled.labels_artifact_id == plain.labels_artifact_id
    assert filled.experiment_hash != plain.experiment_hash
    plain_splits, filled_splits = plain.runs[0].splits, filled.runs[0].splits
    for p, f in zip(plain_splits, filled_splits, strict=True):
        assert f.train_matrix.matrix_artifact_id != p.train_matrix.matrix_artifact_id
        plain_test = pl.read_parquet(p.test_matrix.storage_uri)
        assert plain_test["outcome"].null_count() > 0
        assert pl.read_parquet(f.test_matrix.storage_uri).equals(plain_test)
        plain_outcome = pl.read_parquet(p.train_matrix.storage_uri)["outcome"]
        filled_outcome = pl.read_parquet(f.train_matrix.storage_uri)["outcome"]
        assert plain_outcome.null_count() > 0
        assert filled_outcome.null_count() == 0
        assert (filled_outcome == 0.0).sum() == (
            plain_outcome.null_count() + (plain_outcome == 0.0).sum()
        )

    filled_model = filled_splits[0].model_ids[0]
    assert reconstruct_model_lineage(engine, filled_model).missing_label_fill == 0
    assert (
        reconstruct_model_lineage(
            engine, plain_splits[0].model_ids[0]
        ).missing_label_fill
        is None
    )

    with engine.connection() as conn:
        group_id = conn.execute(
            "select model_group_id from triage.models where model_id = %(m)s",
            {"m": filled_model},
        ).fetchone()["model_group_id"]
    retrained = retrain(engine, group_id, date(2014, 10, 1), storage_dir=storage)
    with engine.connection() as conn:
        config = conn.execute(
            "select config from triage.artifacts where artifact_id = %(a)s",
            {"a": retrained.train_matrix_artifact_id},
        ).fetchone()["config"]
    assert config["missing_label_fill"] == 0


# ------------------------------------------------- target history on the calendar (ADR-0030)

_TS = "triage.component.catwalk.baselines.timeseries"
# Monthly order counts: every customer's orders fall in Jan-Mar 2012, so for any as_of_date
# from 2013 on the months between are missing rows — a sparse series.
_SPARSE_HISTORY = (
    "select customer_id as entity_id, date_trunc('month', order_date)::date as period,"
    " count(*) as value from orders where order_date < {as_of_date} group by 1, 2"
)


def _history_config(fill: str | None) -> dict[str, Any]:
    config = _experiment_config()
    config["problem_type"] = "regression"
    config["grid_config"] = {
        f"{_TS}.Persistence": {},
        f"{_TS}.SeasonalNaive": {"season": [3]},
    }
    config["history_query"] = _SPARSE_HISTORY
    config["history_period"] = "1 month"
    config["history_series_width"] = 18
    config["target_history_lags"] = 2
    if fill is not None:
        config["fill_missing_periods"] = fill
    return config


def test_history_gaps_stop_the_run_before_any_model_is_fitted(
    db_pool_greenfield, tmp_path
):
    from triage.adapters.target_history import HistoryGapsError

    engine = db_pool_greenfield
    _seed_source(engine)

    with pytest.raises(
        HistoryGapsError, match="SeasonalNaive need a complete calendar"
    ):
        run_experiment(
            engine,
            _history_config(None),
            storage=LocalStorage(),
            storage_root=str(tmp_path / "store"),
            random_seed=42,
        )
    with engine.connection() as conn:
        n_models = conn.execute("select count(*) as n from triage.models").fetchone()[
            "n"
        ]
    assert n_models == 0


def test_zero_filled_history_fits_both_baselines(db_pool_greenfield, tmp_path):
    engine = db_pool_greenfield
    _seed_source(engine)

    experiment = run_experiment(
        engine,
        _history_config("zero"),
        storage=LocalStorage(),
        storage_root=str(tmp_path / "store"),
        random_seed=42,
    )

    with engine.connection() as conn:
        types = {
            r["model_type"]
            for r in conn.execute(
                "select distinct mg.model_type from triage.models m"
                " join triage.model_groups mg using (model_group_id)"
                " where m.run_id = %(r)s",
                {"r": experiment.runs[0].run_id},
            ).fetchall()
        }
    assert types == {f"{_TS}.Persistence", f"{_TS}.SeasonalNaive"}
