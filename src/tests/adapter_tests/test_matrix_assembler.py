"""Matrix-assembler lifecycle + leakage-boundary tests (ADR-0008, ADR-0009, ADR-0015).

Seeds tiny source tables, builds a cohort + labels via the F1 builders, then assembles a
TRAIN and a TEST matrix through :func:`triage.adapters.build_matrix`. Asserts the seam and
the two ADR boundaries:

* the artifact DAG (matrix -> [one feature slice per date, cohort, labels]; test_matrix -> train_matrix);
* ``triage.matrices`` rows keyed by ``matrix_uuid == as_uuid(artifact_id)``;
* fit-based statistics persisted in the TRAIN matrix metadata;
* **the leakage property** — a fit-based fill in the TEST matrix equals the TRAIN-computed
  statistic, NOT the test split's own statistic (the fixture is built so they differ);
* **as_of_boundary exclusive** — a feature contribution knowable only ON the as_of_date is
  excluded (strict ``<``);
* a rerun is a cache hit (same matrix_uuid, no duplicate artifacts).
"""

import tempfile
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from triage.adapters.cohort import build_cohort
from triage.adapters.imputation import ImputationPolicy
from triage.adapters.labels import build_labels
from triage.adapters.matrix import build_matrix
from triage.adapters.temporal import TemporalConfig
from triage.derivation import as_uuid
from triage.profiles.storage import LocalStorage

# One train as_of_date, one test as_of_date — distinct so train-only fitting is observable.
TRAIN_AS_OF = date(2014, 1, 1)
TEST_AS_OF = date(2014, 7, 1)
LABEL_TIMESPAN = "6 months"

# Cohort: the three customers exist on every as_of_date (a date-independent roster).
COHORT_QUERY = (
    "select customer_id as entity_id from customers where {as_of_date} is not null"
)

# Classification labels: outcome read from a labels source in the [as_of, as_of+span) window.
LABEL_QUERY = (
    "select entity_id, outcome from label_src"
    " where knowledge_date >= date {as_of_date}"
    " and knowledge_date < date {as_of_date} + {label_timespan}"
)


def _temporal_config() -> TemporalConfig:
    return TemporalConfig.model_validate(
        {
            "feature_start_time": "2010-01-01",
            "feature_end_time": "2015-01-01",
            "label_start_time": "2013-01-01",
            "label_end_time": "2015-01-01",
            "model_update_frequency": "6 months",
            "training_as_of_date_frequencies": "1 month",
            "test_as_of_date_frequencies": "1 month",
            "max_training_histories": "6 months",
            "test_durations": "0 days",
            "label_timespans": "6 months",
        }
    )


def _featurizer_config() -> dict[str, Any]:
    """A two-entity ER graph: customers (target) with orders. P3650D = ~10y window.

    The wide P3650D interval makes the aggregation effectively all-history so the boundary
    is the only thing that excludes an order — letting us isolate the exclusive-``<`` test.
    """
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


def _seed_lineage(engine) -> str:
    with engine.connection() as conn:
        conn.execute(
            "insert into triage.experiments (experiment_hash, config, problem_type)"
            " values ('exp-matrix', '{}'::jsonb, 'classification')"
        )
        run_id = conn.execute(
            "insert into triage.runs (experiment_hash, profile)"
            " values ('exp-matrix', 'local') returning run_id"
        ).fetchone()["run_id"]
    return str(run_id)


def _seed_source(engine) -> None:
    """Source tables, designed so the leakage + boundary properties are observable.

    customers: 1, 2, 3 (all in the cohort, all as_of_dates).
    orders, with the wide all-history interval:
      * entity 1 has orders BEFORE the train as_of (2013-12-01, amount 100) AND before the
        test as_of (those plus 2014-06-01, amount 300). So entity 1 always has a non-null
        mean -> it never needs fit-based imputation; it sets the train statistic.
      * entity 2 has NO orders -> its MEAN(amount) is NULL on BOTH train and test, so it is
        the row whose fit-based mean fill we inspect.
      * entity 3 has a *large* order (amount 1000) dated EXACTLY on the test as_of
        (2014-07-01). With the exclusive boundary that order is NOT knowable on 2014-07-01,
        so entity 3's MEAN(amount) is NULL on the test side (boundary assertion) — and 3 has
        no earlier orders, so it too needs the fit-based fill on test.

    The train mean of amount is computed from entity 1 only (100.0). On the test side the
    *non-null* amounts would be entity 1's {100, 300} (mean 200) — deliberately different
    from the train statistic. The leakage assertion checks entity 2/3's filled value equals
    the TRAIN mean (100.0), not any test-derived number.
    """
    with engine.connection() as conn:
        conn.execute(
            "create table customers"
            " (customer_id bigint primary key, signup_date date, age int)"
        )
        conn.execute(
            "insert into customers (customer_id, signup_date, age) values"
            " (1, date '2010-01-01', 30),"
            " (2, date '2010-01-01', 40),"
            " (3, date '2010-01-01', 50)"
        )
        conn.execute(
            "create table orders"
            " (order_id bigint primary key, customer_id bigint,"
            "  order_date date, amount double precision)"
        )
        conn.execute(
            "insert into orders (order_id, customer_id, order_date, amount) values"
            " (10, 1, date '2013-12-01', 100.0),"  # before train + test
            " (11, 1, date '2014-06-01', 300.0),"  # before test only
            " (30, 3, date '2014-07-01', 1000.0)"  # ON the test as_of (boundary)
        )
        # Labels: entity 1, 2, 3 each get an outcome in both windows.
        conn.execute(
            "create table label_src"
            " (entity_id bigint, knowledge_date date, outcome double precision)"
        )
        conn.execute(
            "insert into label_src (entity_id, knowledge_date, outcome) values"
            " (1, date '2014-02-01', 1.0), (2, date '2014-03-01', 0.0),"
            " (3, date '2014-04-01', 1.0),"
            " (1, date '2014-08-01', 0.0), (2, date '2014-09-01', 1.0),"
            " (3, date '2014-10-01', 0.0)"
        )


def _build_cohort_and_labels(engine, run_id, as_of_dates) -> tuple[str, str]:
    """Build one cohort + labels spanning the given as_of_dates.

    Realistic pattern (adapter-spec §1.5): a single cohort/labels span every split's
    as_of_dates, and each matrix INNER-JOINs to select only its own split's dates. The
    config carries the dates so a train-only and an all-dates cohort hash distinctly.
    """
    cohort_hash = build_cohort(
        engine,
        run_id,
        cohort_query_template=COHORT_QUERY,
        as_of_dates=as_of_dates,
        config={"query": COHORT_QUERY, "as_of_dates": [str(d) for d in as_of_dates]},
        source_pins={"customers": "v1"},
    )
    label_hash = build_labels(
        engine,
        run_id,
        cohort_artifact_id=cohort_hash,
        label_query_template=LABEL_QUERY,
        as_of_dates=as_of_dates,
        label_timespans=[LABEL_TIMESPAN],
        problem_type="classification",
        config={"query": LABEL_QUERY, "as_of_dates": [str(d) for d in as_of_dates]},
        source_pins={"label_src": "v1"},
    )
    return cohort_hash, label_hash


def _mean_amount_feature(feature_names) -> str:
    """The non-interval MEAN(orders.amount) feature column (the fit-based target)."""
    for name in feature_names:
        if name.startswith("MEAN(orders.amount)") and "interval" not in name:
            return name
    raise AssertionError(f"no MEAN(orders.amount) feature in {feature_names}")


def _read_parquet_value(storage_uri, feature, entity_id) -> float | None:
    frame = pl.read_parquet(storage_uri)
    row = frame.filter(pl.col("entity_id") == entity_id)
    assert row.height == 1, f"entity {entity_id} not unique in {storage_uri}"
    return row.get_column(feature)[0]


def test_train_then_test_matrix_full_lifecycle(db_pool_greenfield, tmp_path):
    engine = db_pool_greenfield
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    temporal = _temporal_config()
    # mean fill for measures; counts/sums keep featurizer's fit-free zero (the `all` fallback
    # is fit-free zero, with an explicit fit-based mean for the `mean` metric).
    policy = ImputationPolicy.model_validate(
        {"all": {"type": "zero"}, "mean": {"type": "mean"}}
    )
    storage = str(tmp_path / "matrices")

    # One cohort + labels span both split dates (adapter-spec §1.5); each matrix selects
    # its own split date via the inner join.
    cohort, labels = _build_cohort_and_labels(engine, run_id, [TRAIN_AS_OF, TEST_AS_OF])

    # ---- TRAIN matrix
    train = build_matrix(
        engine,
        run_id,
        featurizer_config=_featurizer_config(),
        cohort_artifact_id=cohort,
        labels_artifact_id=labels,
        temporal_config=temporal,
        imputation_policy=policy,
        matrix_kind="train",
        as_of_dates=[TRAIN_AS_OF],
        label_timespan=LABEL_TIMESPAN,
        storage=LocalStorage(),
        storage_root=storage,
        lookback="6 months",
        source_pins={"customers": "v1", "orders": "v1", "label_src": "v1"},
    )

    # Parquet written; matrices row keyed by as_uuid(artifact_id)
    import os

    assert os.path.exists(train.storage_uri)
    with engine.connection() as conn:
        mrow = conn.execute(
            "select matrix_uuid, artifact_id, matrix_kind, storage_uri,"
            " num_entities, num_features, metadata"
            " from triage.matrices where artifact_id = %(a)s",
            {"a": train.matrix_artifact_id},
        ).fetchone()
    assert str(mrow["matrix_uuid"]) == str(as_uuid(train.matrix_artifact_id))
    assert mrow["matrix_kind"] == "train"
    assert mrow["num_entities"] == 3  # all three cohort entities on the one as_of_date

    # artifact DAG: matrix -> [one feature slice per date, cohort, labels]
    with engine.connection() as conn:
        parents = {
            r["parent_id"]
            for r in conn.execute(
                "select parent_id from triage.artifact_inputs where artifact_id = %(a)s",
                {"a": train.matrix_artifact_id},
            ).fetchall()
        }
    assert len(train.feature_slice_artifact_ids) == 1
    assert parents == {*train.feature_slice_artifact_ids, cohort, labels}

    # a slice has no input edge (no cohort edge: GC would keep an old grid's cohort live)
    with engine.connection() as conn:
        fg_parents = [
            r["parent_id"]
            for r in conn.execute(
                "select parent_id from triage.artifact_inputs where artifact_id = %(a)s",
                {"a": train.feature_slice_artifact_ids[0]},
            ).fetchall()
        ]
    assert fg_parents == []

    # fit-based stat persisted in TRAIN metadata: the mean over the TRAIN split only.
    feature = _mean_amount_feature(train.feature_names)
    stats = mrow["metadata"]["fit_based_stats"]
    assert feature in stats
    assert stats[feature]["stat"] == "mean"
    # Only entity 1 has a non-null mean on the train side (its single order, amount 100).
    train_fitted_mean = stats[feature]["value"]
    assert train_fitted_mean == pytest.approx(100.0)

    # ---- TEST matrix (same cohort/labels; reuses the train-fitted stats — the leakage edge)
    test = build_matrix(
        engine,
        run_id,
        featurizer_config=_featurizer_config(),
        cohort_artifact_id=cohort,
        labels_artifact_id=labels,
        temporal_config=temporal,
        imputation_policy=policy,
        matrix_kind="test",
        as_of_dates=[TEST_AS_OF],
        label_timespan=LABEL_TIMESPAN,
        storage=LocalStorage(),
        storage_root=storage,
        train_matrix_artifact_id=train.matrix_artifact_id,
        source_pins={"customers": "v1", "orders": "v1", "label_src": "v1"},
    )

    # test_matrix -> train_matrix edge (the leakage-boundary dependency)
    with engine.connection() as conn:
        test_parents = {
            r["parent_id"]
            for r in conn.execute(
                "select parent_id from triage.artifact_inputs where artifact_id = %(a)s",
                {"a": test.matrix_artifact_id},
            ).fetchall()
        }
    assert train.matrix_artifact_id in test_parents
    assert {cohort, labels, *test.feature_slice_artifact_ids} <= test_parents

    # ---- THE LEAKAGE PROPERTY ----------------------------------------------------------
    # Entity 2 has no orders -> its MEAN(amount) is NULL pre-fill on both sides. The fill it
    # receives in the TEST matrix MUST be the TRAIN statistic (100.0), NOT a test-derived
    # number. The test split's own non-null amounts are {100, 300} (mean 200), so a leak
    # would show up as ~200. We assert exactly the train value.
    test_fill_entity2 = _read_parquet_value(test.storage_uri, feature, 2)
    assert test_fill_entity2 == pytest.approx(train_fitted_mean)  # == 100.0
    assert test_fill_entity2 != pytest.approx(200.0)  # the leak would be ~200

    # The reused stats are exactly the train stats (no recompute on test).
    with engine.connection() as conn:
        test_meta = conn.execute(
            "select metadata from triage.matrices where artifact_id = %(a)s",
            {"a": test.matrix_artifact_id},
        ).fetchone()["metadata"]
    assert test_meta["fit_based_stats"][feature]["value"] == pytest.approx(100.0)

    # ---- as_of_boundary EXCLUSIVE -------------------------------------------------------
    # Entity 3's only order is dated EXACTLY on the test as_of (2014-07-01). With strict
    # ``<`` it is NOT knowable on that date, so entity 3's MEAN(amount) was NULL pre-fill and
    # therefore got the same train fill (100.0). If the boundary were inclusive (``<=``), the
    # 1000.0 order would have produced a non-null mean of 1000.0 for entity 3 -> no fill.
    test_fill_entity3 = _read_parquet_value(test.storage_uri, feature, 3)
    assert test_fill_entity3 == pytest.approx(
        100.0
    )  # imputed -> order excluded by ``<``
    assert test_fill_entity3 != pytest.approx(
        1000.0
    )  # the on-date order is NOT knowable

    # Entity 1's mean on test is a real (non-imputed) value from its pre-as_of orders.
    test_value_entity1 = _read_parquet_value(test.storage_uri, feature, 1)
    assert test_value_entity1 == pytest.approx(
        200.0
    )  # {100, 300} both before 2014-07-01


def test_matrix_cache_hit_on_rerun(db_pool_greenfield, tmp_path):
    engine = db_pool_greenfield
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    temporal = _temporal_config()
    policy = ImputationPolicy.model_validate({"all": {"type": "zero"}})
    storage = str(tmp_path / "matrices")
    cohort_tr, labels_tr = _build_cohort_and_labels(engine, run_id, [TRAIN_AS_OF])

    kwargs: dict[str, Any] = dict(
        featurizer_config=_featurizer_config(),
        cohort_artifact_id=cohort_tr,
        labels_artifact_id=labels_tr,
        temporal_config=temporal,
        imputation_policy=policy,
        matrix_kind="train",
        as_of_dates=[TRAIN_AS_OF],
        label_timespan=LABEL_TIMESPAN,
        storage=LocalStorage(),
        storage_root=storage,
        source_pins={"customers": "v1", "orders": "v1", "label_src": "v1"},
    )
    first = build_matrix(engine, run_id, **kwargs)
    assert first.cache_hit is False
    second = build_matrix(engine, run_id, **kwargs)
    assert second.cache_hit is True
    assert second.matrix_artifact_id == first.matrix_artifact_id

    # No duplicate matrix artifact / matrices row
    with engine.connection() as conn:
        n_matrices = conn.execute(
            "select count(*) as n from triage.matrices"
        ).fetchone()["n"]
        n_artifacts = conn.execute(
            "select count(*) as n from triage.artifacts where kind = 'matrix'"
        ).fetchone()["n"]
    assert n_matrices == 1
    assert n_artifacts == 1


def test_test_matrix_requires_train_parent(db_pool_greenfield, tmp_path):
    engine = db_pool_greenfield
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    cohort_te, labels_te = _build_cohort_and_labels(engine, run_id, [TEST_AS_OF])
    with pytest.raises(ValueError, match="train_matrix_artifact_id"):
        build_matrix(
            engine,
            run_id,
            featurizer_config=_featurizer_config(),
            cohort_artifact_id=cohort_te,
            labels_artifact_id=labels_te,
            temporal_config=_temporal_config(),
            imputation_policy=ImputationPolicy.model_validate(
                {"all": {"type": "zero"}}
            ),
            matrix_kind="test",
            as_of_dates=[TEST_AS_OF],
            label_timespan=LABEL_TIMESPAN,
            storage=LocalStorage(),
            storage_root=str(tmp_path / "matrices"),
            train_matrix_artifact_id=None,  # the error
            source_pins={"customers": "v1", "orders": "v1", "label_src": "v1"},
        )


# ---------------------------------------------------------------------------
# Categorical encoding (adapter-spec §4) — pure-function unit tests.
# Train-fit, deterministic, code 0 reserved for unknown; the test matrix reuses
# the train map verbatim (a test-only category → 0, never refit — the ADR-0009 edge).
# ---------------------------------------------------------------------------


def test_categorical_features_detects_only_string_columns():
    from triage.adapters.matrix import _categorical_features

    frame = pl.DataFrame(
        {
            "count(x)": [1, 2],
            "facility_type": ["restaurant", "grocery"],
            "lat": [1.0, 2.0],
        }
    )
    assert _categorical_features(frame, ["count(x)", "facility_type", "lat"]) == [
        "facility_type"
    ]


def test_fit_cat_encoding_is_train_only_sorted_zero_reserved():
    from triage.adapters.matrix import _fit_cat_encoding

    frame = pl.DataFrame(
        {"facility_type": ["grocery", "restaurant", "grocery", None, "bakery"]}
    )
    # sorted categories, codes start at 1 (0 reserved), NULL dropped from the vocabulary.
    assert _fit_cat_encoding(frame, "facility_type") == {
        "bakery": 1,
        "grocery": 2,
        "restaurant": 3,
    }


def test_apply_cat_encoding_maps_unknown_and_null_to_zero():
    from triage.adapters.matrix import _apply_cat_encoding

    # the train-fitted map (e.g. read back from the train matrix's metadata for the test split)
    encodings = {"facility_type": {"bakery": 1, "grocery": 2, "restaurant": 3}}
    # a TEST frame: a seen category, a train-unseen category, and a NULL
    frame = pl.DataFrame({"facility_type": ["grocery", "school", None]})
    out = _apply_cat_encoding(frame, encodings)
    assert out.get_column("facility_type").to_list() == [2, 0, 0]
    assert (
        out.schema["facility_type"] == pl.Int32
    )  # numeric now → safe for to_numpy()/sklearn


def test_apply_cat_encoding_noop_when_no_encodings():
    from triage.adapters.matrix import _apply_cat_encoding

    frame = pl.DataFrame({"count(x)": [1, 2, 3]})
    out = _apply_cat_encoding(frame, {})
    assert out.get_column("count(x)").to_list() == [1, 2, 3]


def test_fit_cat_encoding_high_cardinality_still_encodes(caplog):
    from triage.adapters.matrix import _MAX_CAT_CARDINALITY, _fit_cat_encoding

    n = _MAX_CAT_CARDINALITY + 5
    frame = pl.DataFrame({"id_like": [f"v{i}" for i in range(n)]})
    enc = _fit_cat_encoding(frame, "id_like")
    # the guard warns but still encodes (ordinal stays one column — no width blow-up)
    assert len(enc) == n
    assert min(enc.values()) == 1  # 0 stays reserved for unknown


# ---------------------------------------------------------------------------
# Fit-free imputation + the no-NULL guard (ADR-0009, adapter-spec §3).
# Regression for the gap where featurizer's count-like-only zero-fill left
# recency/tenure (and any measure under an `all: zero` policy) as NULL → NaN
# silently reached the model (trees tolerated it; GradientBoosting/LogReg crashed).
# ---------------------------------------------------------------------------


def test_apply_fit_free_zero_fills_fitfree_and_leaves_fit_based_untouched():
    from triage.adapters.matrix import _apply_fit_free

    # `days_since(...)` stands in for the recency/tenure primitives featurizer leaves NULL.
    frame = pl.DataFrame(
        {
            "count(orders.id)": [1, None, 3],  # fit-free (all→zero)
            "days_since(orders.dt)": [
                None,
                5.0,
                None,
            ],  # the bug-class column → all→zero
            "MEAN(orders.amount)": [
                1.0,
                None,
                3.0,
            ],  # fit-based → must NOT be touched here
        }
    )
    policy = ImputationPolicy.model_validate(
        {"all": {"type": "zero"}, "mean": {"type": "mean"}}
    )
    out = _apply_fit_free(frame, list(frame.columns), policy)
    assert out.get_column("count(orders.id)").to_list() == [1, 0, 3]
    assert out.get_column("days_since(orders.dt)").to_list() == [0.0, 5.0, 0.0]
    # fit-based stays NULL here (filled later by _apply_fit_based, not the fit-free pass)
    assert out.get_column("MEAN(orders.amount)").null_count() == 1


def test_apply_fit_free_constant_uses_declared_value():
    from triage.adapters.matrix import _apply_fit_free

    policy = ImputationPolicy.model_validate({"all": {"type": "constant", "value": -1}})
    frame = pl.DataFrame({"days_since(x)": [None, 2.0]})
    out = _apply_fit_free(frame, ["days_since(x)"], policy)
    assert out.get_column("days_since(x)").to_list() == [-1.0, 2.0]


def test_check_no_nulls_remain_passes_when_clean():
    from triage.adapters.matrix import _check_no_nulls_remain

    frame = pl.DataFrame({"count(x)": [1, 2], "MEAN(x)": [1.0, 2.0]})
    policy = ImputationPolicy.model_validate({"all": {"type": "zero"}})
    _check_no_nulls_remain(frame, ["count(x)", "MEAN(x)"], policy)  # no raise


def test_check_no_nulls_remain_raises_naming_offender_and_rule():
    from triage.adapters.matrix import _check_no_nulls_remain

    frame = pl.DataFrame(
        {"MEAN(x)": [1.0, None]}
    )  # fit-based stat un-computable → NULL left
    policy = ImputationPolicy.model_validate(
        {"all": {"type": "zero"}, "mean": {"type": "mean"}}
    )
    with pytest.raises(ValueError, match=r"MEAN\(x\).*mean"):
        _check_no_nulls_remain(frame, ["MEAN(x)"], policy)


def test_fit_free_zero_fills_measures_so_nan_intolerant_model_trains(
    db_pool_greenfield, tmp_path
):
    """End-to-end regression: with a fit-free `all: zero` policy and NO fit-based mean rule,
    featurizer leaves MEAN(amount) NULL for the order-less entity. The adapter's fit-free pass
    must zero-fill it, so (a) no NaN reaches the Parquet and (b) a GradientBoostingClassifier
    — which REJECTS NaN, unlike the tree ensembles that masked the bug — trains end-to-end.
    Mirrors the recency/tenure-NaN crash deepgrid surfaced on real data.
    """
    import math

    from sklearn.ensemble import GradientBoostingClassifier

    engine = db_pool_greenfield
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    policy = ImputationPolicy.model_validate({"all": {"type": "zero"}})  # all fit-free
    cohort, labels = _build_cohort_and_labels(engine, run_id, [TRAIN_AS_OF])

    train = build_matrix(
        engine,
        run_id,
        featurizer_config=_featurizer_config(),
        cohort_artifact_id=cohort,
        labels_artifact_id=labels,
        temporal_config=_temporal_config(),
        imputation_policy=policy,
        matrix_kind="train",
        as_of_dates=[TRAIN_AS_OF],
        label_timespan=LABEL_TIMESPAN,
        storage=LocalStorage(),
        storage_root=str(tmp_path / "matrices"),
        source_pins={"customers": "v1", "orders": "v1", "label_src": "v1"},
    )

    # entity 2 has no orders → MEAN(amount) would be NULL without the fit-free fill.
    mean_feat = _mean_amount_feature(train.feature_names)
    assert _read_parquet_value(train.storage_uri, mean_feat, 2) == pytest.approx(0.0)

    # No NULL and no NaN in ANY feature column (what the old code silently violated).
    frame = pl.read_parquet(train.storage_uri)
    for feature in train.feature_names:
        col = frame.get_column(feature)
        assert col.null_count() == 0, f"{feature} still has NULLs"
        if frame.schema[feature] in (pl.Float32, pl.Float64):
            assert not any(v is not None and math.isnan(v) for v in col.to_list()), (
                f"{feature} has NaN"
            )

    # GradientBoosting rejects NaN, so a successful fit proves the matrix is clean. feature_names
    # is now fully numeric (the target temporal_ix leak is dropped by _numeric_feature_columns —
    # see test_target_temporal_ix_dropped_from_feature_set), so we fit on it directly.
    labeled = frame.filter(pl.col("outcome").is_not_null())
    features = labeled.select(train.feature_names).to_numpy()
    target = labeled.get_column("outcome").to_numpy()
    GradientBoostingClassifier(n_estimators=3, max_depth=2, random_state=0).fit(
        features, target
    )


# ---------------------------------------------------------------------------
# Non-numeric leak guard (the target entity's temporal_ix reaches the feature set).
# featurizer passes the target's temporal_ix through as a Date-typed feature column;
# _feature_columns only strips keys + __missing flags, so without the guard it would
# survive into feature_names and crash model._design_X's frame.select(...).to_numpy().
# ---------------------------------------------------------------------------


def test_numeric_feature_columns_drops_non_numeric_and_keeps_numeric():
    from triage.adapters.matrix import _numeric_feature_columns

    frame = pl.DataFrame(
        {
            "count(orders.id)": [1, 2],  # Int64 — kept
            "MEAN(orders.amount)": [1.0, 2.0],  # Float64 — kept
            "facility_type": [7, 8],  # ordinal-encoded Int32 — kept
            "signup_date": [date(2010, 1, 1), date(2011, 1, 1)],  # Date leak — dropped
        }
    )
    cols = ["count(orders.id)", "MEAN(orders.amount)", "facility_type", "signup_date"]
    kept = _numeric_feature_columns(frame, cols)
    assert kept == ["count(orders.id)", "MEAN(orders.amount)", "facility_type"]
    assert "signup_date" not in kept


def test_target_temporal_ix_dropped_from_feature_set(db_pool_greenfield, tmp_path):
    """End-to-end: the fixture's target ``customers`` carries ``temporal_ix: signup_date``, which
    featurizer emits as a Date feature column. The assembler must drop it so (a) ``feature_names``
    is fully numeric and (b) the written Parquet's declared feature set carries no Date column —
    the matrix is model-ready for any estimator, not just the NaN-tolerant trees.
    """
    engine = db_pool_greenfield
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    policy = ImputationPolicy.model_validate({"all": {"type": "zero"}})
    cohort, labels = _build_cohort_and_labels(engine, run_id, [TRAIN_AS_OF])

    train = build_matrix(
        engine,
        run_id,
        featurizer_config=_featurizer_config(),
        cohort_artifact_id=cohort,
        labels_artifact_id=labels,
        temporal_config=_temporal_config(),
        imputation_policy=policy,
        matrix_kind="train",
        as_of_dates=[TRAIN_AS_OF],
        label_timespan=LABEL_TIMESPAN,
        storage=LocalStorage(),
        storage_root=str(tmp_path / "matrices"),
        source_pins={"customers": "v1", "orders": "v1", "label_src": "v1"},
    )

    # signup_date (the target temporal_ix) must not survive into the declared feature set,
    # and num_features must match the (numeric) feature_names exactly.
    assert "signup_date" not in train.feature_names
    assert train.num_features == len(train.feature_names)

    frame = pl.read_parquet(train.storage_uri)
    numeric = (pl.Float32, pl.Float64, pl.Int8, pl.Int16, pl.Int32, pl.Int64)
    for feature in train.feature_names:
        assert frame.schema[feature] in numeric, (
            f"{feature} is {frame.schema[feature]} — feature set must be fully numeric"
        )
    # the leaked Date column is dropped from the Parquet entirely (not merely excluded)
    assert "signup_date" not in frame.columns


def _keyed_featurizer_config(*, declare_region: bool = False) -> dict[str, Any]:
    """``_featurizer_config`` plus two identifier columns on the target that are not features.

    ``customers.region_id`` is the key of a second relationship (customers -> region_stats),
    and ``customers.store_id`` is an ``index`` variable. featurizer carries both next to
    ``customer_id`` and leaves both out of its feature manifest (#50). With
    ``declare_region`` the user also declares ``region_id`` as a numeric variable, which
    puts it in the manifest.
    """
    config = _featurizer_config()
    customers = config["entities"][0]
    customers["variables"] = {**customers["variables"], "store_id": {"type": "index"}}
    if declare_region:
        customers["variables"]["region_id"] = {"type": "numeric"}
    config["entities"].append(
        {
            "alias": "region_stats",
            "id": "stat_id",
            "table": "region_stats",
            "temporal_ix": "stat_date",
            "variables": {"visits": {"type": "numeric"}},
        }
    )
    config["relationships"].append(
        {
            "parent": {"entity": "customers", "key": "region_id"},
            "child": {"entity": "region_stats", "key": "region_id"},
        }
    )
    return config


def _seed_keyed_source(engine) -> None:
    """``_seed_source`` plus the target's two identifier columns and the region child."""
    _seed_source(engine)
    with engine.connection() as conn:
        conn.execute(
            "alter table customers add column region_id bigint,"
            " add column store_id bigint"
        )
        conn.execute(
            "update customers set region_id = 700 + customer_id % 2,"
            " store_id = 9000 + customer_id"
        )
        conn.execute(
            "create table region_stats (stat_id bigint primary key, region_id bigint,"
            " stat_date date, visits double precision)"
        )
        conn.execute(
            "insert into region_stats values"
            " (1, 700, date '2013-01-01', 5.0), (2, 701, date '2013-02-01', 7.0)"
        )


def _carried_keys_of(config: dict[str, Any]) -> list[str]:
    from featurizer import Featurizer

    from triage.adapters.matrix import _carried_key_columns, _featurizer_config_yaml

    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
        handle.write(_featurizer_config_yaml(config))
    try:
        return _carried_key_columns(Featurizer(handle.name, validate=True))
    finally:
        Path(handle.name).unlink()


def test_carried_key_columns_are_the_identifiers_the_manifest_leaves_out():
    """The target's relationship key, its index variable and its clock are not features."""
    assert sorted(_carried_keys_of(_keyed_featurizer_config())) == [
        "region_id",
        "signup_date",
        "store_id",
    ]
    # A key the user also declares as a variable is in the manifest, so it stays a feature.
    assert sorted(_carried_keys_of(_keyed_featurizer_config(declare_region=True))) == [
        "signup_date",
        "store_id",
    ]


def test_a_targets_relationship_keys_stay_out_of_the_matrix(
    db_pool_greenfield, tmp_path
):
    """#50: the target's carried identifier columns reached the design matrix as features.

    featurizer emits ``region_id`` (a relationship key) and ``store_id`` (an ``index``
    variable) next to the target id. Neither is in its feature manifest, and before the fix
    both landed in ``feature_names`` as numbers, a surrogate key read as an ordinal.
    """
    engine = db_pool_greenfield
    run_id = _seed_lineage(engine)
    _seed_keyed_source(engine)
    policy = ImputationPolicy.model_validate({"all": {"type": "zero"}})
    cohort, labels = _build_cohort_and_labels(engine, run_id, [TRAIN_AS_OF])

    train = build_matrix(
        engine,
        run_id,
        featurizer_config=_keyed_featurizer_config(),
        cohort_artifact_id=cohort,
        labels_artifact_id=labels,
        temporal_config=_temporal_config(),
        imputation_policy=policy,
        matrix_kind="train",
        as_of_dates=[TRAIN_AS_OF],
        label_timespan=LABEL_TIMESPAN,
        storage=LocalStorage(),
        storage_root=str(tmp_path / "matrices"),
        source_pins={
            "customers": "v1",
            "orders": "v1",
            "region_stats": "v1",
            "label_src": "v1",
        },
    )

    assert "region_id" not in train.feature_names
    assert "store_id" not in train.feature_names
    # The relationship still feeds features: only the key itself leaves.
    assert any(
        name.startswith("SUM(region_stats.visits") for name in train.feature_names
    )
    frame = pl.read_parquet(train.storage_uri)
    assert "region_id" not in frame.columns
    assert "store_id" not in frame.columns


def test_cohort_row_the_target_clock_hides_is_dropped_loudly(
    db_pool_greenfield, tmp_path, monkeypatch
):
    """A cohort member whose target ``temporal_ix`` falls after the as_of_date gets no feature
    row from featurizer 1.3.0 (its ADR-0017). The features ⋈ cohort inner join then drops it,
    which must be said, not done silently.

    Customer 3 signs up on 2014-03-01, after the train as_of_date; the date-independent cohort
    query still lists it. Up to featurizer 1.1.0 it came back as a row of NULL aggregates.
    """
    import triage.adapters.matrix as matrix_module

    engine = db_pool_greenfield
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    with engine.connection() as conn:
        conn.execute(
            "update customers set signup_date = date '2014-03-01' where customer_id = 3"
        )
    warnings: list[str] = []
    monkeypatch.setattr(matrix_module.logger, "warning", warnings.append)
    policy = ImputationPolicy.model_validate({"all": {"type": "zero"}})
    cohort, labels = _build_cohort_and_labels(engine, run_id, [TRAIN_AS_OF, TEST_AS_OF])

    train = build_matrix(
        engine,
        run_id,
        featurizer_config=_featurizer_config(),
        cohort_artifact_id=cohort,
        labels_artifact_id=labels,
        temporal_config=_temporal_config(),
        imputation_policy=policy,
        matrix_kind="train",
        as_of_dates=[TRAIN_AS_OF],
        label_timespan=LABEL_TIMESPAN,
        storage=LocalStorage(),
        storage_root=str(tmp_path / "matrices"),
        source_pins={"customers": "v1", "orders": "v1", "label_src": "v1"},
    )

    frame = pl.read_parquet(train.storage_uri)
    assert sorted(frame.get_column("entity_id").to_list()) == [1, 2]
    dropped = [w for w in warnings if "have no feature row" in w]
    # One row, and only this build's date: the cohort also holds all three on TEST_AS_OF.
    assert len(dropped) == 1
    assert dropped[0].startswith("1 cohort row(s) of the train matrix")
    assert "(3, 2014-01-01)" in dropped[0]
    assert "temporal_ix='signup_date'" in dropped[0]


def _cohort_of(engine, run_id, query, as_of_dates) -> str:
    return build_cohort(
        engine,
        run_id,
        cohort_query_template=query,
        as_of_dates=as_of_dates,
        config={"query": query, "as_of_dates": [str(d) for d in as_of_dates]},
        source_pins={"customers": "v1"},
    )


def test_featurizer_computes_only_the_cohort_pairs(db_pool_greenfield):
    """#8: featurizer reads the cohort's (as_of_date, entity) pairs, not target × dates.

    The cohort holds customer 1 on the train date and customers 1 and 2 on the test date;
    the target table holds three customers. The dense product would be six rows, and the
    cohort artifact spans both dates, so a build for one date must see only that date's pairs.
    """
    from triage.adapters.matrix import _run_featurizer

    engine = db_pool_greenfield
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    cohort = _cohort_of(
        engine,
        run_id,
        "select customer_id as entity_id from customers"
        " where customer_id <= case when {as_of_date} < '2014-06-01' then 1 else 2 end",
        [TRAIN_AS_OF, TEST_AS_OF],
    )

    table, target_id = _run_featurizer(
        engine, _featurizer_config(), [TRAIN_AS_OF], cohort
    )
    frame = pl.from_arrow(table)
    assert isinstance(frame, pl.DataFrame)
    assert frame.select(target_id, "as_of_date").rows() == [(1, TRAIN_AS_OF)]

    table, target_id = _run_featurizer(
        engine, _featurizer_config(), [TEST_AS_OF], cohort
    )
    frame = pl.from_arrow(table)
    assert isinstance(frame, pl.DataFrame)
    assert sorted(frame.get_column(target_id).to_list()) == [1, 2]


def test_a_permanent_as_of_dates_table_survives_a_matrix_build(db_pool_greenfield):
    """The adapter clears its runtime table by the ``pg_temp`` name. Unqualified, on a
    connection with no temp table yet, the name resolves to ``public.as_of_dates``, a table
    the adapter does not own (#8)."""
    from triage.adapters.matrix import _run_featurizer

    engine = db_pool_greenfield
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    with engine.connection() as conn:
        conn.execute("create table public.as_of_dates (as_of_date date)")
    cohort, _ = _build_cohort_and_labels(engine, run_id, [TRAIN_AS_OF])

    _run_featurizer(engine, _featurizer_config(), [TRAIN_AS_OF], cohort)

    with engine.connection() as conn:
        found = conn.execute("select to_regclass('public.as_of_dates') as t").fetchone()
    assert found is not None and found["t"] is not None


# v1.2.1's train-matrix identity keys. A matrix built without the label fill must hash from
# exactly these, so no existing matrix id moves when include_missing_labels_in_train_as ships.
_V121_MATRIX_IDENTITY_KEYS = {
    "temporal_config",
    "feature_group",
    "imputation_policy",
    "matrix_kind",
    "label_timespan",
    "as_of_dates",
    "lookback",
    "target_history_lags",
    "history_query",
    "history_series_width",
}


def _matrix_artifact_config(engine, artifact_id) -> dict[str, Any]:
    with engine.connection() as conn:
        return conn.execute(
            "select config from triage.artifacts where artifact_id = %(a)s",
            {"a": artifact_id},
        ).fetchone()["config"]


def test_missing_label_fill_reaches_the_train_matrix_only(db_pool_greenfield, tmp_path):
    """#21, DSSG's include_missing_labels_in_train_as: a train matrix may count its unlabeled
    rows as 0 or 1; the test matrix keeps them NULL, and so does a train matrix without it."""
    engine = db_pool_greenfield
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    with (
        engine.connection() as conn
    ):  # entity 2 is never "inspected": no label in any window
        conn.execute("delete from label_src where entity_id = 2")
    cohort, labels = _build_cohort_and_labels(engine, run_id, [TRAIN_AS_OF, TEST_AS_OF])
    policy = ImputationPolicy.model_validate(
        {"all": {"type": "zero"}, "mean": {"type": "mean"}}
    )
    pins = {"customers": "v1", "orders": "v1", "label_src": "v1"}

    def build(kind, as_of, fill=None, parent=None):
        return build_matrix(
            engine,
            run_id,
            featurizer_config=_featurizer_config(),
            cohort_artifact_id=cohort,
            labels_artifact_id=labels,
            temporal_config=_temporal_config(),
            imputation_policy=policy,
            matrix_kind=kind,
            as_of_dates=[as_of],
            label_timespan=LABEL_TIMESPAN,
            storage=LocalStorage(),
            storage_root=str(tmp_path / "matrices"),
            train_matrix_artifact_id=parent,
            source_pins=pins,
            missing_label_fill=fill,
        )

    def outcomes(result) -> dict[int, float | None]:
        frame = pl.read_parquet(result.storage_uri)
        return dict(zip(frame["entity_id"].to_list(), frame["outcome"].to_list()))

    dropped = build("train", TRAIN_AS_OF)
    as_zero = build("train", TRAIN_AS_OF, fill=0)
    as_one = build("train", TRAIN_AS_OF, fill=1)
    test = build("test", TEST_AS_OF, parent=as_zero.matrix_artifact_id)

    assert outcomes(dropped) == {1: 1.0, 2: None, 3: 1.0}
    assert outcomes(as_zero) == {1: 1.0, 2: 0.0, 3: 1.0}
    assert outcomes(as_one) == {1: 1.0, 2: 1.0, 3: 1.0}
    assert outcomes(test)[2] is None  # evaluation must never see a filled label

    # Identity: the fill is part of a train matrix only when set.
    ids = {m.matrix_artifact_id for m in (dropped, as_zero, as_one)}
    assert len(ids) == 3
    assert set(_matrix_artifact_config(engine, dropped.matrix_artifact_id)) == (
        _V121_MATRIX_IDENTITY_KEYS
    )
    assert (
        _matrix_artifact_config(engine, as_zero.matrix_artifact_id)[
            "missing_label_fill"
        ]
        == 0
    )

    for kind, parent in (
        ("test", as_zero.matrix_artifact_id),
        ("production", as_zero.matrix_artifact_id),
    ):
        with pytest.raises(ValueError, match="train matrices only"):
            build(kind, TEST_AS_OF, fill=0, parent=parent)


# ------------------------------------------------- target history on the calendar (ADR-0030)

ORDERS_HISTORY = (
    "select customer_id as entity_id, date_trunc('month', order_date)::date as period,"
    " sum(amount) as value from orders where order_date < {as_of_date} group by 1, 2"
)
SEASONAL = "triage.component.catwalk.baselines.timeseries.SeasonalNaive"


def test_history_gaps_fail_the_build_unless_filled(db_pool_greenfield, tmp_path):
    """Entity 1 ordered in 2013-12 and 2014-06 only, so its monthly series has four missing
    months before the test as_of_date. With a complete-calendar baseline in the grid and no
    fill, the build stops with the counts; a filled build places the values on the calendar
    and the fill mode enters identity."""
    from triage.adapters.target_history import HistoryGapsError, TargetHistory

    engine = db_pool_greenfield
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    cohort, labels = _build_cohort_and_labels(engine, run_id, [TRAIN_AS_OF, TEST_AS_OF])
    policy = ImputationPolicy.model_validate({"all": {"type": "zero"}})
    pins = {"customers": "v1", "orders": "v1", "label_src": "v1"}

    def build(fill, complete=(SEASONAL,)):
        return build_matrix(
            engine,
            run_id,
            featurizer_config=_featurizer_config(),
            cohort_artifact_id=cohort,
            labels_artifact_id=labels,
            temporal_config=_temporal_config(),
            imputation_policy=policy,
            matrix_kind="train",
            as_of_dates=[TEST_AS_OF],
            label_timespan=LABEL_TIMESPAN,
            storage=LocalStorage(),
            storage_root=str(tmp_path / "matrices"),
            source_pins=pins,
            target_history=TargetHistory(
                history_query=ORDERS_HISTORY,
                series_width=8,
                history_period="1 month",
                fill_missing_periods=fill,
                complete_calendar_baselines=complete,
            ),
        )

    with pytest.raises(HistoryGapsError, match="1 of 1 target-history series"):
        build(None)

    zero = build("zero")
    null = build("null")
    assert zero.matrix_artifact_id != null.matrix_artifact_id
    assert _matrix_artifact_config(engine, zero.matrix_artifact_id)[
        "history_layout"
    ] == ("calendar")
    assert zero.history_gaps["n_series_with_gaps"] == 1

    row = (
        pl.read_parquet(zero.storage_uri).filter(pl.col("entity_id") == 1).to_dicts()[0]
    )
    assert row["_hist_7"] == 300.0  # 2014-06, 1 month back
    assert [row[f"_hist_{s}"] for s in range(2, 7)] == [0.0] * 5  # 2014-01 .. 2014-05
    assert row["_hist_1"] == 100.0  # 2013-12, 7 months back
    assert row["_hist_0"] is None  # 2013-11: before the series starts

    # Without a complete-calendar baseline the gaps are not an error; a strict reuse of
    # that matrix is checked again against the stored counts.
    lenient = build(None, complete=())
    assert lenient.history_gaps["n_series_with_gaps"] == 1
    with pytest.raises(HistoryGapsError):
        build(None)


# A monthly history over a wider population than the cohort (customers 1-3).
WIDE_HISTORY = (
    "select entity_id, period, value from monthly_history where period < {as_of_date}"
)


def test_history_gaps_outside_the_cohort_do_not_fail_the_build(
    db_pool_greenfield, tmp_path
):
    """#108: a history_query may return entities the cohort does not hold. Entity 99 has a
    gap (2014-04, 2014-05) and no cohort row; entity 1 has a complete series. In strict mode
    (no fill, a complete-calendar baseline in the grid) the build must not stop on entity
    99, and the stored gap counts cover the cohort's series only."""
    from triage.adapters.target_history import TargetHistory

    engine = db_pool_greenfield
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    with engine.connection() as conn:
        conn.execute(
            "create table monthly_history"
            " (entity_id bigint, period date, value double precision)"
        )
        conn.execute(
            "insert into monthly_history (entity_id, period, value) values"
            " (1, date '2014-04-01', 1.0), (1, date '2014-05-01', 2.0),"
            " (1, date '2014-06-01', 3.0),"
            " (99, date '2014-03-01', 5.0), (99, date '2014-06-01', 6.0)"
        )
    cohort, labels = _build_cohort_and_labels(engine, run_id, [TRAIN_AS_OF, TEST_AS_OF])

    result = build_matrix(
        engine,
        run_id,
        featurizer_config=_featurizer_config(),
        cohort_artifact_id=cohort,
        labels_artifact_id=labels,
        temporal_config=_temporal_config(),
        imputation_policy=ImputationPolicy.model_validate({"all": {"type": "zero"}}),
        matrix_kind="train",
        as_of_dates=[TEST_AS_OF],
        label_timespan=LABEL_TIMESPAN,
        storage=LocalStorage(),
        storage_root=str(tmp_path / "matrices"),
        source_pins={"customers": "v1", "orders": "v1", "label_src": "v1"},
        target_history=TargetHistory(
            history_query=WIDE_HISTORY,
            series_width=8,
            history_period="1 month",
            fill_missing_periods=None,
            complete_calendar_baselines=(SEASONAL,),
        ),
    )

    assert result.history_gaps == {
        "n_series": 1,
        "n_series_with_gaps": 0,
        "example": None,
    }
    frame = pl.read_parquet(result.storage_uri)
    assert sorted(frame.get_column("entity_id").to_list()) == [1, 2, 3]
    row = frame.filter(pl.col("entity_id") == 1).to_dicts()[0]
    assert [row["_hist_5"], row["_hist_6"], row["_hist_7"]] == [1.0, 2.0, 3.0]


# ---------------------------------------------------------------------------------------------
# Missing-value flags as features (#117): `zero` and `zero_noflag` must build different matrices.
# ---------------------------------------------------------------------------------------------


def _build_pair(engine, run_id, policy, storage, cohort, labels):
    """A train matrix and its test matrix under ``policy``."""
    common: dict[str, Any] = dict(
        featurizer_config=_featurizer_config(),
        cohort_artifact_id=cohort,
        labels_artifact_id=labels,
        temporal_config=_temporal_config(),
        imputation_policy=policy,
        label_timespan=LABEL_TIMESPAN,
        storage=LocalStorage(),
        storage_root=storage,
        source_pins={"customers": "v1", "orders": "v1", "label_src": "v1"},
    )
    train = build_matrix(
        engine,
        run_id,
        matrix_kind="train",
        as_of_dates=[TRAIN_AS_OF],
        lookback="6 months",
        **common,
    )
    test = build_matrix(
        engine,
        run_id,
        matrix_kind="test",
        as_of_dates=[TEST_AS_OF],
        train_matrix_artifact_id=train.matrix_artifact_id,
        **common,
    )
    return train, test


def test_missing_flags_follow_the_imputation_rule(db_pool_greenfield, tmp_path):
    """A flagging rule trains on ``__missing``; ``zero_noflag`` neither trains on nor writes it.

    Before #117 both policies built the same feature list: every ``__missing`` column was
    written to the Parquet and then removed from ``feature_names``.
    """
    engine = db_pool_greenfield
    run_id = _seed_lineage(engine)
    _seed_source(engine)
    cohort, labels = _build_cohort_and_labels(engine, run_id, [TRAIN_AS_OF, TEST_AS_OF])

    flagged = ImputationPolicy.model_validate(
        {"all": {"type": "zero"}, "mean": {"type": "mean"}}
    )
    noflag = ImputationPolicy.model_validate(
        {"all": {"type": "zero_noflag"}, "mean": {"type": "mean"}}
    )
    train_f, test_f = _build_pair(
        engine, run_id, flagged, str(tmp_path / "f"), cohort, labels
    )
    train_n, test_n = _build_pair(
        engine, run_id, noflag, str(tmp_path / "n"), cohort, labels
    )

    base = [n for n in train_f.feature_names if not n.endswith("__missing")]
    flags_f = [n for n in train_f.feature_names if n.endswith("__missing")]
    flags_n = [n for n in train_n.feature_names if n.endswith("__missing")]

    # `zero` and the fit-based `mean` both flag: one flag per feature, data-independent.
    assert sorted(flags_f) == sorted(f"{n}__missing" for n in base)
    # `zero_noflag` flags nothing; the fit-based `mean` keeps its flag (D2).
    mean_flags = sorted(f"{n}__missing" for n in base if n.startswith("MEAN("))
    assert len(mean_flags) == 2 and sorted(flags_n) == mean_flags
    assert set(train_f.feature_names) != set(train_n.feature_names)

    # A flag no rule asks for is not written to the Parquet either.
    written = [
        c
        for c in pl.read_parquet(train_n.storage_uri).columns
        if c.endswith("__missing")
    ]
    assert written == flags_n

    # The flag carries the pre-fill missingness: entity 2 has no orders, entity 1 has one.
    flag = f"{_mean_amount_feature(base)}__missing"
    assert _read_parquet_value(train_f.storage_uri, flag, 2) == 1
    assert _read_parquet_value(train_f.storage_uri, flag, 1) == 0
    # A feature with no NULL in these rows still has its flag, filled with 0.
    age_flags = [f for f in flags_f if f.startswith("age")]
    assert age_flags and _read_parquet_value(train_f.storage_uri, age_flags[0], 1) == 0

    # Train and test share one feature list, so their models share one model group.
    assert test_f.feature_names == train_f.feature_names
    assert test_n.feature_names == train_n.feature_names


def test_align_missing_flags_adds_absent_and_drops_unasked():
    from triage.adapters.matrix import _align_missing_flags

    frame = pl.DataFrame(
        {"a": [1, 2], "a__missing": [0, 1], "b": [3, 4], "b__missing": [1, 0]}
    )
    out = _align_missing_flags(frame, ["a__missing", "c__missing"])
    assert out.columns == ["a", "a__missing", "b", "c__missing"]
    assert out.get_column("c__missing").to_list() == [0, 0]
    assert out.get_column("a__missing").to_list() == [0, 1]
