"""Validation of the in-Postgres metric functions (ADR-0007).

The ``0002_metric_functions`` migration creates PL/pgSQL functions that compute
precision@k / recall@k / AUC-ROC / average-precision / regression RMSE-MAE-R²
and SQL bias group-bys over the greenfield ``triage.*`` schema. This test is the
ADR-0007 proof that the SQL is correct: it stands up the greenfield schema via
alembic, inserts a small KNOWN fixture into models/matrices/predictions/labels/
protected_groups, calls the functions, and asserts the resulting
``triage.evaluations`` / ``triage.bias_metrics`` rows equal hand-computed (and
sklearn-computed) reference values.
"""

import json
import math
import re

import numpy as np
import pytest
from psycopg.errors import NumericValueOutOfRange
from sklearn import metrics as skmetrics
from sklearn.calibration import calibration_curve

from triage.component.catwalk.in_pg_evaluation import (
    compute_bias_in_db,
    evaluate_in_db,
)
from triage.component.catwalk.metrics import expected_calibration_error, pinball_loss
from triage.component.results_schema import downgrade_db, upgrade_db

LABEL_TIMESPAN = "6 months"
AS_OF_DATE = "2014-01-01"


@pytest.fixture
def greenfield_engine(db_pool_greenfield):
    """Greenfield ``triage`` schema + the 0002 metric functions, via the shared
    ``db_pool_greenfield`` conftest fixture (alembic 0001 -> head), as a pool."""
    return db_pool_greenfield


# A small KNOWN fixture. 10 labeled entities. (score, outcome) pairs chosen so
# every metric has an unambiguous hand-computed value and the top-k cutoff falls
# on a clean boundary (no score ties across the k=5 line for the deterministic
# checks; a deliberate tie is added separately for the tie-bound check).
#
# entity: 1    2    3    4    5    6    7    8    9   10
# score : .95  .90  .85  .80  .75  .60  .50  .40  .30  .20
# label : 1    1    0    1    0    1    0    0    1    0
SCORES = [0.95, 0.90, 0.85, 0.80, 0.75, 0.60, 0.50, 0.40, 0.30, 0.20]
LABELS = [1, 1, 0, 1, 0, 1, 0, 0, 1, 0]
ENTITY_IDS = list(range(1, 11))


def _seed_model(pool):
    """Insert the lineage rows a prediction needs (artifact -> model_group ->
    model), returning the new model_id. Mirrors the 0001 FK chain."""
    with pool.connection() as conn:
        # experiment + run for built_by_run / provenance (nullable, but tidy)
        conn.execute(
            "insert into triage.experiments (experiment_hash, config, problem_type) "
            "values ('exp1', '{}'::jsonb, 'classification')"
        )
        # model node artifact (models.model_hash references artifacts.artifact_id)
        conn.execute(
            "insert into triage.artifacts (artifact_id, logical_id, kind, config) "
            "values ('model-art-1', 'model-logical-1', 'model', '{}'::jsonb)"
        )
        conn.execute(
            "insert into triage.model_groups "
            "(model_group_hash, model_type, hyperparameters, feature_list) "
            "values ('mg1', 'sklearn.tree.DecisionTreeClassifier', '{}'::jsonb, "
            "ARRAY['f1','f2'])"
        )
        model_id = conn.execute(
            "insert into triage.models "
            "(model_group_id, model_hash, train_end_time) "
            "select model_group_id, 'model-art-1', date '2013-07-01' "
            "from triage.model_groups where model_group_hash = 'mg1' "
            "returning model_id"
        ).fetchone()["model_id"]
    return model_id


def _seed_predictions_and_labels(pool, model_id, scores, labels, entity_ids):
    with pool.connection() as conn:
        # labels node artifact (labels.label_hash references artifacts.artifact_id)
        conn.execute(
            "insert into triage.artifacts (artifact_id, logical_id, kind, config) "
            "values ('labels-art-1', 'labels-logical-1', 'labels', '{}'::jsonb)"
        )
        for eid, score, label in zip(entity_ids, scores, labels):
            conn.execute(
                "insert into triage.predictions "
                "(model_id, entity_id, as_of_date, split_kind, score) "
                "values (%(m)s, %(e)s, %(d)s, 'test', %(s)s)",
                {"m": model_id, "e": eid, "d": AS_OF_DATE, "s": score},
            )
            conn.execute(
                "insert into triage.labels "
                "(label_hash, entity_id, as_of_date, label_timespan, outcome) "
                "values ('labels-art-1', %(e)s, %(d)s, cast(%(ts)s as interval), %(o)s)",
                {"e": eid, "d": AS_OF_DATE, "ts": LABEL_TIMESPAN, "o": float(label)},
            )


def _eval_row(pool, model_id, metric, parameter=""):
    with pool.connection() as conn:
        row = conn.execute(
            "select value, value_worst, value_best, value_expected, value_std, "
            "num_labeled, num_positive from triage.evaluations "
            "where model_id = %(m)s and metric = %(metric)s and parameter = %(p)s "
            "and as_of_date = %(d)s",
            {"m": model_id, "metric": metric, "p": parameter, "d": AS_OF_DATE},
        ).fetchone()
    return row


# ----------------------------------------------------------------- classification


def test_precision_recall_at_k_absolute(greenfield_engine):
    """precision@5_abs / recall@5_abs vs hand + sklearn reference."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)

    n_written = evaluate_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        metric_config={
            "metrics": ["precision@", "recall@", "auc_roc", "average_precision"],
            "thresholds": ["5_abs"],
        },
    )
    assert n_written == 4  # precision@5_abs, recall@5_abs, auc_roc, average_precision

    # Top-5 by score: entities 1..5, labels [1,1,0,1,0] -> 3 TP.
    top5_labels = LABELS[:5]
    n_positive = sum(LABELS)  # 5
    expected_precision = sum(top5_labels) / 5  # 3/5 = 0.6
    expected_recall = sum(top5_labels) / n_positive  # 3/5 = 0.6

    p = _eval_row(engine, model_id, "precision@", "5_abs")
    r = _eval_row(engine, model_id, "recall@", "5_abs")

    assert p["value"] == pytest.approx(expected_precision)
    assert r["value"] == pytest.approx(expected_recall)
    assert p["num_labeled"] == 10
    assert p["num_positive"] == n_positive
    assert r["num_labeled"] == 10

    # No score ties at the boundary -> deterministic worst == best == value.
    assert p["value_worst"] == pytest.approx(expected_precision)
    assert p["value_best"] == pytest.approx(expected_precision)

    # Random-ranking hypergeometric baseline for precision@k: expected = base rate.
    base_rate = n_positive / 10  # 0.5
    assert p["value_expected"] == pytest.approx(base_rate)
    k, N, K = 5, 10, n_positive
    expected_std = math.sqrt(k * base_rate * (1 - base_rate) * (N - k) / (N - 1)) / k
    assert p["value_std"] == pytest.approx(expected_std)

    # recall random baseline: expected = k/N.
    assert r["value_expected"] == pytest.approx(k / N)


def test_precision_recall_at_k_percentage(greenfield_engine):
    """precision@30_pct on 10 labeled rows -> ceil(0.30*10)=3 selected."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)

    evaluate_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        metric_config={"metrics": ["precision@", "recall@"], "thresholds": ["30_pct"]},
    )
    # Top-3 labels [1,1,0] -> 2 TP. precision = 2/3, recall = 2/5.
    p = _eval_row(engine, model_id, "precision@", "30_pct")
    r = _eval_row(engine, model_id, "recall@", "30_pct")
    assert p["value"] == pytest.approx(2 / 3)
    assert r["value"] == pytest.approx(2 / 5)


def test_auc_roc_matches_sklearn(greenfield_engine):
    """Mann-Whitney AUC in SQL == sklearn roc_auc_score."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)

    evaluate_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        metric_config={"metrics": ["auc_roc"], "thresholds": []},
    )
    expected_auc = skmetrics.roc_auc_score(LABELS, SCORES)
    auc = _eval_row(engine, model_id, "auc_roc", "")
    assert auc["value"] == pytest.approx(expected_auc)
    assert auc["value_worst"] is None  # scalar metric: no tie bounds
    assert auc["num_positive"] == sum(LABELS)


def test_auc_roc_with_score_ties_matches_sklearn(greenfield_engine):
    """AUC mid-rank handling for tied scores == sklearn."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    # introduce a score tie across the class boundary
    scores = [0.9, 0.8, 0.8, 0.8, 0.5, 0.4, 0.3, 0.2, 0.1, 0.05]
    labels = [1, 1, 0, 1, 0, 1, 0, 0, 1, 0]
    _seed_predictions_and_labels(engine, model_id, scores, labels, ENTITY_IDS)

    evaluate_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        metric_config={"metrics": ["auc_roc"], "thresholds": []},
    )
    expected_auc = skmetrics.roc_auc_score(labels, scores)
    auc = _eval_row(engine, model_id, "auc_roc", "")
    assert auc["value"] == pytest.approx(expected_auc)


def test_average_precision_matches_sklearn(greenfield_engine):
    """Average precision (PR-AUC) in SQL == sklearn average_precision_score."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)

    evaluate_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        metric_config={"metrics": ["average_precision"], "thresholds": []},
    )
    expected_ap = skmetrics.average_precision_score(LABELS, SCORES)
    ap = _eval_row(engine, model_id, "average_precision", "")
    assert ap["value"] == pytest.approx(expected_ap)


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_average_precision_matches_sklearn_on_tied_scores(greenfield_engine, seed):
    """A block of tied scores is one threshold, as in sklearn: every row of the block enters
    the list together, so the order of the rows inside it does not change the value."""
    engine = greenfield_engine
    rng = np.random.default_rng(seed)
    scores = rng.integers(0, 6, 60) / 5.0  # six distinct values: every row is in a tie
    labels = (rng.random(60) < 0.2 + 0.6 * scores).astype(int).tolist()
    entity_ids = list(range(1, 61))
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, scores.tolist(), labels, entity_ids)

    evaluate_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        metric_config={"metrics": ["average_precision"], "thresholds": []},
    )
    ap = _eval_row(engine, model_id, "average_precision", "")
    expected = skmetrics.average_precision_score(labels, scores)
    assert ap["value"] == pytest.approx(expected, abs=1e-9)


def test_migration_0032_recomputes_stored_average_precision(db_pool_greenfield, db_url):
    """A value stored by the 0015 function is corrected on upgrade; downgrade restores the
    function (not the value)."""
    engine = db_pool_greenfield
    scores = [0.8, 0.8, 0.8, 0.8, 0.4, 0.4, 0.4, 0.4, 0.1, 0.1]
    labels = [0, 0, 1, 1, 1, 0, 0, 0, 1, 0]
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, scores, labels, ENTITY_IDS)
    with engine.connection() as conn:  # the matrix lineage the recompute reads
        conn.execute(
            "insert into triage.artifacts (artifact_id, logical_id, kind, config)"
            " values ('matrix-ap', 'matrix-ap', 'matrix', '{}'::jsonb)"
        )
        conn.execute(
            "insert into triage.artifact_inputs (artifact_id, parent_id)"
            " values ('matrix-ap', 'labels-art-1')"
        )
        conn.execute(
            "insert into triage.matrices (matrix_uuid, artifact_id, matrix_kind,"
            " storage_uri, label_timespan) values (gen_random_uuid(), 'matrix-ap', 'test',"
            " 'mem://ap', cast(%(ts)s as interval))",
            {"ts": LABEL_TIMESPAN},
        )
        conn.execute(
            "update triage.predictions set matrix_uuid ="
            " (select matrix_uuid from triage.matrices where artifact_id = 'matrix-ap')"
        )
    config = {"metrics": ["average_precision"], "thresholds": []}
    expected = skmetrics.average_precision_score(labels, scores)

    downgrade_db(dburl=db_url, revision="0031_common_rows_and_coverage")
    evaluate_in_db(engine, model_id, AS_OF_DATE, LABEL_TIMESPAN, metric_config=config)
    stale = _eval_row(engine, model_id, "average_precision", "")["value"]
    assert abs(stale - expected) > 1e-3  # the entity-id tiebreak moved it

    upgrade_db(dburl=db_url, revision="head")
    assert _eval_row(engine, model_id, "average_precision", "")[
        "value"
    ] == pytest.approx(expected, abs=1e-9)

    downgrade_db(dburl=db_url, revision="0031_common_rows_and_coverage")
    evaluate_in_db(engine, model_id, AS_OF_DATE, LABEL_TIMESPAN, metric_config=config)
    assert _eval_row(engine, model_id, "average_precision", "")[
        "value"
    ] == pytest.approx(stale)
    upgrade_db(dburl=db_url, revision="head")


def test_precision_at_k_tie_bounds(greenfield_engine):
    """When the top-k boundary falls inside a score-tie block, value_worst /
    value_best bracket the deterministic realized value."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    scores = [0.95, 0.80, 0.80, 0.80, 0.50, 0.40, 0.30, 0.20, 0.10, 0.05]
    labels = [1, 1, 0, 1, 0, 0, 0, 0, 0, 0]
    _seed_predictions_and_labels(engine, model_id, scores, labels, ENTITY_IDS)

    evaluate_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        metric_config={"metrics": ["precision@"], "thresholds": ["2_abs"]},
    )
    p = _eval_row(engine, model_id, "precision@", "2_abs")
    assert p["value_worst"] == pytest.approx(0.5)
    assert p["value_best"] == pytest.approx(1.0)
    # deterministic realized value sits within [worst, best]
    assert p["value_worst"] <= p["value"] <= p["value_best"]


# --------------------------------------------------------------------- regression


def test_regression_metrics_match_sklearn(greenfield_engine):
    """RMSE / MAE / R² in SQL == sklearn / numpy reference."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    # score = prediction, outcome = actual (continuous target, ADR-0010).
    preds = [2.5, 0.0, 2.0, 8.0, 1.5, 3.0, 5.5, 7.0, 4.0, 6.0]
    actual = [3.0, -0.5, 2.0, 7.0, 1.0, 2.5, 6.0, 6.5, 4.5, 5.5]
    _seed_predictions_and_labels(engine, model_id, preds, actual, ENTITY_IDS)

    evaluate_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        metric_config={"regression_metrics": ["rmse", "mae", "r2"]},
    )
    expected_rmse = math.sqrt(skmetrics.mean_squared_error(actual, preds))
    expected_mae = skmetrics.mean_absolute_error(actual, preds)
    expected_r2 = skmetrics.r2_score(actual, preds)

    rmse = _eval_row(engine, model_id, "rmse", "")
    mae = _eval_row(engine, model_id, "mae", "")
    r2 = _eval_row(engine, model_id, "r2", "")
    assert rmse["value"] == pytest.approx(expected_rmse)
    assert mae["value"] == pytest.approx(expected_mae)
    assert r2["value"] == pytest.approx(expected_r2)
    # scalar regression metrics carry no tie bounds / positive count
    assert rmse["value_worst"] is None
    assert rmse["num_positive"] is None
    assert rmse["num_labeled"] == 10


# regression preds/actual reused by the pinball tests (Phase 5).
_PINBALL_PREDS = [2.5, 0.0, 2.0, 8.0, 1.5, 3.0, 5.5, 7.0, 4.0, 6.0]
_PINBALL_ACTUAL = [3.0, -0.5, 2.0, 7.0, 1.0, 2.5, 6.0, 6.5, 4.5, 5.5]


def test_pinball_matches_numpy_parity(greenfield_engine):
    """In-PG ``pinball@τ`` == the numpy ``pinball_loss`` to 1e-9 for every default quantile,
    scored as the τ-quantile model each one applies to (0030: ``forecast_quantile``)."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(
        engine, model_id, _PINBALL_PREDS, _PINBALL_ACTUAL, ENTITY_IDS
    )

    for tau in (0.5, 0.8, 0.95):
        with engine.connection() as conn:
            conn.execute(
                "update triage.models set forecast_quantile = %(q)s where model_id = %(m)s",
                {"q": tau, "m": model_id},
            )
        evaluate_in_db(
            engine,
            model_id,
            AS_OF_DATE,
            LABEL_TIMESPAN,
            metric_config={"regression_metrics": [f"pinball@{tau}"]},
        )
        row = _eval_row(engine, model_id, f"pinball@{tau}", "")
        assert row is not None, f"no evaluation row for pinball@{tau}"
        assert row["value"] == pytest.approx(
            pinball_loss(_PINBALL_ACTUAL, _PINBALL_PREDS, tau), abs=1e-9
        )
        assert row["num_labeled"] == 10
    # τ=0.5 pinball is exactly half the MAE
    assert pinball_loss(_PINBALL_ACTUAL, _PINBALL_PREDS, 0.5) == pytest.approx(
        skmetrics.mean_absolute_error(_PINBALL_ACTUAL, _PINBALL_PREDS) / 2
    )


def test_pinball_is_lower_is_better_and_surfaces_in_catalog(greenfield_engine):
    """pinball is a loss: ``higher_is_better('pinball@τ')`` is false, and once an evaluation
    exists the ``metric_catalog`` view surfaces it with ``higher_is_better = false`` — which is
    what audition ranks on (ascending)."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(
        engine, model_id, _PINBALL_PREDS, _PINBALL_ACTUAL, ENTITY_IDS
    )
    evaluate_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        metric_config={"regression_metrics": ["pinball@0.9"]},
    )

    with engine.connection() as conn:
        hib = conn.execute(
            "select triage.higher_is_better('pinball@0.9') as h"
        ).fetchone()["h"]
        cat = conn.execute(
            "select higher_is_better from triage.metric_catalog where metric = 'pinball@0.9'"
        ).fetchone()

    assert hib is False
    assert cat is not None and cat["higher_is_better"] is False


def test_migration_0020_round_trips(db_pool_greenfield, db_url):
    """0020 downgrades (pinball@ rejected as unknown) and re-upgrades (accepted) cleanly —
    the migration is reversible."""
    engine = db_pool_greenfield
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(
        engine, model_id, _PINBALL_PREDS, _PINBALL_ACTUAL, ENTITY_IDS
    )

    downgrade_db(dburl=db_url, revision="0019_task_framing")
    with pytest.raises(Exception, match="unknown regression metric"):
        evaluate_in_db(
            engine,
            model_id,
            AS_OF_DATE,
            LABEL_TIMESPAN,
            metric_config={"regression_metrics": ["pinball@0.9"]},
        )

    upgrade_db(dburl=db_url, revision="head")
    written = evaluate_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        metric_config={"regression_metrics": ["pinball@0.9"]},
    )
    assert written == 1


# ------------------------------------------------------------- probability metrics (#6)


def _evaluate(engine, model_id, metrics):
    return evaluate_in_db(
        engine, model_id, AS_OF_DATE, LABEL_TIMESPAN, metric_config={"metrics": metrics}
    )


def test_probability_metrics_match_sklearn(greenfield_engine):
    """``brier``, ``log_loss`` and ``ece@<bins>`` equal their references to 1e-9.

    The fixture's scores sit exactly on bin edges (0.2 at 10 bins; 0.5 and 0.75 at 4), where
    a binning convention shows: calibration_curve puts an edge score in the lower bin.
    """
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)

    written = _evaluate(engine, model_id, ["brier", "log_loss", "ece@10", "ece@4"])
    assert written == 4

    expected = {
        "brier": skmetrics.brier_score_loss(LABELS, SCORES),
        "log_loss": skmetrics.log_loss(LABELS, SCORES, labels=[0, 1]),
        "ece@10": expected_calibration_error(LABELS, SCORES, 10),
        "ece@4": expected_calibration_error(LABELS, SCORES, 4),
    }
    for metric, value in expected.items():
        row = _eval_row(engine, model_id, metric)
        assert row is not None, f"no evaluation row for {metric}"
        assert row["value"] == pytest.approx(value, abs=1e-9), metric
        assert (row["num_labeled"], row["num_positive"]) == (10, 5)
        assert row["value_worst"] is None and row["value_expected"] is None


@pytest.mark.parametrize("n_bins", [1, 2, 4, 10])
def test_ece_bins_are_calibration_curves_bins(n_bins):
    """The reference bins the way sklearn does: per non-empty bin, its mean label and mean
    score are calibration_curve's ``prob_true`` and ``prob_pred``."""
    y = (np.asarray(LABELS) > 0).astype(float)
    p = np.asarray(SCORES)
    bins = np.searchsorted(np.linspace(0.0, 1.0, n_bins + 1)[1:-1], p)
    filled = sorted(set(bins))
    prob_true, prob_pred = calibration_curve(LABELS, SCORES, n_bins=n_bins)
    assert prob_true == pytest.approx([y[bins == b].mean() for b in filled])
    assert prob_pred == pytest.approx([p[bins == b].mean() for b in filled])
    weights = [np.sum(bins == b) / len(p) for b in filled]
    assert expected_calibration_error(LABELS, SCORES, n_bins) == pytest.approx(
        float(np.dot(weights, np.abs(prob_true - prob_pred)))
    )


def test_ece_by_hand():
    # 2 bins: {0.1, 0.4, 0.5} (0.5 is the inner edge, so the lower bin) and {0.9}.
    # Lower: |1 − 1.0| = 0; upper: |1 − 0.9| = 0.1; ECE = 0.1 / 4.
    assert expected_calibration_error(
        [0, 1, 0, 1], [0.1, 0.4, 0.5, 0.9], 2
    ) == pytest.approx(0.025)


def test_log_loss_clips_certain_wrong_scores_like_sklearn(greenfield_engine):
    """A score of exactly 0 or 1 on the wrong label is clipped to [eps, 1 − eps], not ±inf."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    scores = [1.0, 0.0, 1.0, 0.0, 0.5]
    labels = [0, 1, 1, 0, 1]
    _seed_predictions_and_labels(engine, model_id, scores, labels, [1, 2, 3, 4, 5])

    _evaluate(engine, model_id, ["log_loss"])

    row = _eval_row(engine, model_id, "log_loss")
    assert row["value"] == pytest.approx(
        skmetrics.log_loss(labels, scores, labels=[0, 1]), abs=1e-9
    )


def test_probability_metrics_are_null_for_scores_that_are_not_probabilities(
    greenfield_engine,
):
    """A margin or a raw ranking score has no probability to score. The row is written with a
    NULL value, as r2 is on a constant target, so a mixed grid does not fail the run."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    margins = [2.5, 1.0, -0.3, 0.8, -1.2, 0.1, 0.4, -2.0, 0.9, 0.0]
    _seed_predictions_and_labels(engine, model_id, margins, LABELS, ENTITY_IDS)

    assert _evaluate(engine, model_id, ["brier", "log_loss", "ece@10"]) == 3
    for metric in ("brier", "log_loss", "ece@10"):
        row = _eval_row(engine, model_id, metric)
        assert row["value"] is None, metric
        assert row["num_labeled"] == 10


@pytest.mark.parametrize("metric", ["ece@0", "ece@ten", "ece@", "ece@2.5"])
def test_ece_rejects_a_bin_count_that_is_not_a_positive_whole_number(
    greenfield_engine, metric
):
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)
    with pytest.raises(Exception, match="positive whole number of bins"):
        _evaluate(engine, model_id, [metric])


def test_probability_metrics_are_losses_and_a_custom_direction_can_be_registered(
    greenfield_engine,
):
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)
    _evaluate(engine, model_id, ["brier", "ece@10"])

    def hib(conn, metric):
        return conn.execute(
            "select triage.higher_is_better(%(m)s) as h", {"m": metric}
        ).fetchone()["h"]

    with engine.connection() as conn:
        for loss in ("brier", "log_loss", "ece@10", "ece@15", "rmse", "pinball@0.9"):
            assert hib(conn, loss) is False, loss
        assert hib(conn, "auc_roc") is True
        # An unregistered, unknown metric keeps the old default.
        assert hib(conn, "my_loss") is True
        assert hib(conn, "custom@3") is True

        conn.execute(
            "insert into triage.metric_directions (metric, higher_is_better, note) values"
            " ('my_loss', false, 'exact name'),"
            " ('custom@', false, 'a family: every custom@<x>'),"
            " ('custom@7', true, 'a longer, exact row wins over its family'),"
            " ('brier', true, 'a registered row overrides the built-in list')"
        )
        assert hib(conn, "my_loss") is False
        assert hib(conn, "my_loss_2") is True  # exact, not a prefix
        assert hib(conn, "custom@3") is False
        assert hib(conn, "custom@7") is True
        assert hib(conn, "brier") is True
        # The catalog audition ranks on reads the registered direction.
        catalog = conn.execute(
            "select higher_is_better from triage.metric_catalog where metric = 'brier'"
        ).fetchone()
        assert catalog is not None and catalog["higher_is_better"] is True


def test_migration_0023_round_trips(db_pool_greenfield, db_url):
    """0023 downgrades (the metrics are unknown again, the directions table is gone, the
    function is immutable again) and re-upgrades cleanly."""
    engine = db_pool_greenfield
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)

    downgrade_db(dburl=db_url, revision="0022_audition_window")
    with pytest.raises(Exception, match="unknown classification metric"):
        _evaluate(engine, model_id, ["brier"])
    with engine.connection() as conn:
        state = conn.execute(
            "select to_regclass('triage.metric_directions') as t,"
            " (select provolatile from pg_proc where proname = 'higher_is_better') as v"
        ).fetchone()
    assert state["t"] is None and state["v"] == "i"

    upgrade_db(dburl=db_url, revision="head")
    assert _evaluate(engine, model_id, ["brier", "log_loss", "ece@10"]) == 3


# ------------------------------------------- squared errors below float8's range (#123)

# 1e-200 squared is 1e-400: float8 cannot hold it, and PostgreSQL raises instead of
# rounding to 0 the way numpy does.
_TINY = 1e-200


def test_brier_with_a_score_whose_square_underflows(greenfield_engine):
    engine = greenfield_engine
    model_id = _seed_model(engine)
    scores = [0.9, _TINY, 0.0, 0.3]
    labels = [1, 0, 0, 1]
    _seed_predictions_and_labels(engine, model_id, scores, labels, [1, 2, 3, 4])

    assert _evaluate(engine, model_id, ["brier"]) == 1

    row = _eval_row(engine, model_id, "brier")
    assert row["value"] == pytest.approx(
        skmetrics.brier_score_loss(labels, scores), abs=1e-12
    )
    assert row["num_labeled"] == 4


def test_rmse_and_r2_with_an_error_whose_square_underflows(greenfield_engine):
    engine = greenfield_engine
    model_id = _seed_model(engine)
    preds = [_TINY, 2.0, 3.5, -1.0]
    actual = [0.0, 2.5, 3.0, -1.0]
    _seed_predictions_and_labels(engine, model_id, preds, actual, [1, 2, 3, 4])

    evaluate_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        metric_config={"regression_metrics": ["rmse", "r2"]},
    )

    assert _eval_row(engine, model_id, "rmse")["value"] == pytest.approx(
        math.sqrt(skmetrics.mean_squared_error(actual, preds))
    )
    assert _eval_row(engine, model_id, "r2")["value"] == pytest.approx(
        skmetrics.r2_score(actual, preds)
    )


def _function_sources(pool):
    with pool.connection() as conn:
        rows = conn.execute(
            "select p.oid::regprocedure::text as signature, p.prosrc as source"
            " from pg_proc p where p.pronamespace = 'triage'::regnamespace"
        ).fetchall()
    return {r["signature"]: r["source"] for r in rows}


def test_migration_0044_changes_only_the_squares(db_pool_greenfield, db_url):
    """The bodies 0044 replaces are the live ones: apart from the squares nothing differs,
    so no metric a later revision added to a function is lost."""
    downgrade_db(dburl=db_url, revision="0044_squared_error_underflow")
    after = _function_sources(db_pool_greenfield)
    downgrade_db(dburl=db_url, revision="0043_target_history_kind")
    before = _function_sources(db_pool_greenfield)

    assert set(after) - set(before) == {"triage.square(double precision)"}
    assert set(before) <= set(after)
    changed = {s for s in before if before[s] != after[s]}
    assert {s.split("(")[0] for s in changed} == {
        "triage.probability_metric",
        "triage.regression_metric",
        "triage.common_rows_metrics",
        "triage.regression_residual_summary",
    }
    for s in changed:
        squared = re.sub(r"power\((.+), 2\)", r"triage.square(\1)", before[s])
        assert after[s] == squared, s


def test_migration_0044_round_trips(db_pool_greenfield, db_url):
    """0044 downgrades (the square raises again, the helper is gone) and re-upgrades."""
    engine = db_pool_greenfield
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, [0.9, _TINY], [1, 0], [1, 2])

    downgrade_db(dburl=db_url, revision="0043_target_history_kind")
    with pytest.raises(NumericValueOutOfRange, match="underflow"):
        _evaluate(engine, model_id, ["brier"])
    with engine.connection() as conn:
        assert (
            conn.execute(
                "select to_regprocedure('triage.square(double precision)') as f"
            ).fetchone()["f"]
            is None
        )

    upgrade_db(dburl=db_url, revision="head")
    assert _evaluate(engine, model_id, ["brier"]) == 1


# ------------------------------------------------------------------------- bias


def _seed_protected_groups(pool, entity_ids, groups, attribute_name="race"):
    with pool.connection() as conn:
        for eid, g in zip(entity_ids, groups):
            conn.execute(
                "insert into triage.protected_groups "
                "(entity_id, as_of_date, attribute_name, attribute_value) "
                "values (%(e)s, %(d)s, %(a)s, %(v)s)",
                {"e": eid, "d": AS_OF_DATE, "a": attribute_name, "v": g},
            )


def test_bias_metrics_group_by_and_disparity(greenfield_engine):
    """SQL bias group-by computes per-group selection rate + disparity vs the
    reference (largest) group, matching hand computation."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)
    groups = ["A", "A", "A", "A", "A", "A", "B", "B", "B", "B"]
    _seed_protected_groups(engine, ENTITY_IDS, groups)

    n = compute_bias_in_db(
        engine, model_id, AS_OF_DATE, LABEL_TIMESPAN, parameter="5_abs"
    )
    assert n > 0

    with engine.connection() as conn:
        rows = conn.execute(
            "select attribute_value, value, ref_group_value, disparity "
            "from triage.bias_metrics "
            "where model_id = %(m)s and metric = 'selection_rate' "
            "and attribute_name = 'race' order by attribute_value",
            {"m": model_id},
        ).fetchall()
    by_group = {row["attribute_value"]: row for row in rows}
    assert by_group["A"]["value"] == pytest.approx(5 / 6)
    assert by_group["B"]["value"] == pytest.approx(0.0)
    # reference group is the larger one, A
    assert by_group["A"]["ref_group_value"] == "A"
    assert by_group["B"]["ref_group_value"] == "A"
    # disparity of A vs itself == 1.0; B vs A == 0.
    assert by_group["A"]["disparity"] == pytest.approx(1.0)
    assert by_group["B"]["disparity"] == pytest.approx(0.0)

    # group_size is a count -> no disparity
    with engine.connection() as conn:
        gsize = conn.execute(
            "select attribute_value, value, disparity from triage.bias_metrics "
            "where model_id = %(m)s and metric = 'group_size' "
            "and attribute_name = 'race' order by attribute_value",
            {"m": model_id},
        ).fetchall()
    gmap = {r["attribute_value"]: r for r in gsize}
    assert gmap["A"]["value"] == pytest.approx(6)
    assert gmap["B"]["value"] == pytest.approx(4)
    assert gmap["A"]["disparity"] is None


def test_bias_metrics_explicit_reference_group(greenfield_engine):
    """A caller-supplied reference group overrides the largest-group default."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)
    groups = ["A", "A", "A", "A", "A", "A", "B", "B", "B", "B"]
    _seed_protected_groups(engine, ENTITY_IDS, groups)

    compute_bias_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        parameter="5_abs",
        ref_groups={"race": "B"},
    )
    with engine.connection() as conn:
        rows = conn.execute(
            "select attribute_value, ref_group_value from triage.bias_metrics "
            "where model_id = %(m)s and metric = 'selection_rate' "
            "and attribute_name = 'race'",
            {"m": model_id},
        ).fetchall()
    for row in rows:
        assert row["ref_group_value"] == "B"


def test_bias_metrics_full_confusion_set_and_tau(greenfield_engine):
    """Migration 0014: fnr / for / npv match hand computation, the zero-reference
    disparity guard holds, and the SQL fairness verdict follows τ.

    k=5 cut over SCORES: selected = e1..e5. Group A = e1..e6, B = e7..e10.
      A: fn=1 (e6), tn=0, pos=4, not-selected=1 -> fnr=1/4, for=1/1, npv=0/1
      B: fn=1 (e9), tn=3, pos=1, not-selected=4 -> fnr=1/1, for=1/4, npv=3/4
    Reference = A (largest): fnr disparity B = 4.0; for disparity B = 0.25;
    npv reference value is 0.0 -> npv disparity is NULL for every group (guard).
    """
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)
    groups = ["A", "A", "A", "A", "A", "A", "B", "B", "B", "B"]
    _seed_protected_groups(engine, ENTITY_IDS, groups)

    compute_bias_in_db(engine, model_id, AS_OF_DATE, LABEL_TIMESPAN, parameter="5_abs")

    def _rows(metric):
        with engine.connection() as conn:
            rows = conn.execute(
                "select attribute_value, value, disparity, tau, passes_fairness "
                "from triage.bias_metrics "
                "where model_id = %(m)s and metric = %(metric)s "
                "and attribute_name = 'race' order by attribute_value",
                {"m": model_id, "metric": metric},
            ).fetchall()
        return {r["attribute_value"]: r for r in rows}

    fnr = _rows("fnr")
    assert fnr["A"]["value"] == pytest.approx(0.25)
    assert fnr["B"]["value"] == pytest.approx(1.0)
    assert fnr["B"]["disparity"] == pytest.approx(4.0)
    assert fnr["A"]["passes_fairness"] is True  # disparity 1.0 vs itself
    assert fnr["B"]["passes_fairness"] is False  # 4.0 outside [0.8, 1.25]
    assert fnr["B"]["tau"] == pytest.approx(0.8)

    for_rate = _rows("for")
    assert for_rate["A"]["value"] == pytest.approx(1.0)
    assert for_rate["B"]["value"] == pytest.approx(0.25)
    assert for_rate["B"]["disparity"] == pytest.approx(0.25)
    assert for_rate["B"]["passes_fairness"] is False

    npv = _rows("npv")
    assert npv["A"]["value"] == pytest.approx(0.0)
    assert npv["B"]["value"] == pytest.approx(0.75)
    # reference (A) npv is 0.0 -> disparity undefined for the whole attribute
    assert npv["A"]["disparity"] is None
    assert npv["B"]["disparity"] is None
    assert npv["B"]["passes_fairness"] is None  # no verdict without a disparity

    # counts carry neither τ nor a verdict
    gsize = _rows("group_size")
    assert gsize["A"]["tau"] is None
    assert gsize["A"]["passes_fairness"] is None

    # τ is config, not constant: at τ=0.2 the band is [0.2, 5.0] — B's 'for'
    # disparity (0.25) now passes, and the idempotent upsert updates the verdict.
    compute_bias_in_db(
        engine, model_id, AS_OF_DATE, LABEL_TIMESPAN, parameter="5_abs", tau=0.2
    )
    for_rate = _rows("for")
    assert for_rate["B"]["tau"] == pytest.approx(0.2)
    assert for_rate["B"]["passes_fairness"] is True
    fnr = _rows("fnr")
    assert fnr["B"]["passes_fairness"] is True  # 4.0 sits inside [0.2, 5.0]


# ------------------------------------------------------------------ idempotency


def test_evaluate_model_is_idempotent(greenfield_engine):
    """Re-running evaluate_model upserts in place (no duplicate PK rows)."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)

    cfg = {"metrics": ["precision@", "auc_roc"], "thresholds": ["5_abs"]}
    evaluate_in_db(engine, model_id, AS_OF_DATE, LABEL_TIMESPAN, metric_config=cfg)
    evaluate_in_db(engine, model_id, AS_OF_DATE, LABEL_TIMESPAN, metric_config=cfg)

    with engine.connection() as conn:
        count = conn.execute(
            "select count(*) as n from triage.evaluations where model_id = %(m)s",
            {"m": model_id},
        ).fetchone()["n"]
    # 2 metrics (precision@5_abs, auc_roc) -> 2 rows even after two runs.
    assert count == 2


def test_empty_labeled_set_is_safe(greenfield_engine):
    """A model with predictions but no matching labels writes count-only rows
    rather than dividing by zero."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    # predictions only, no labels at this timespan
    with engine.connection() as conn:
        conn.execute(
            "insert into triage.artifacts (artifact_id, logical_id, kind, config) "
            "values ('labels-art-1', 'labels-logical-1', 'labels', '{}'::jsonb)"
        )
        for eid, score in zip(ENTITY_IDS, SCORES):
            conn.execute(
                "insert into triage.predictions "
                "(model_id, entity_id, as_of_date, split_kind, score) "
                "values (%(m)s, %(e)s, %(d)s, 'test', %(s)s)",
                {"m": model_id, "e": eid, "d": AS_OF_DATE, "s": score},
            )

    evaluate_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        metric_config={"metrics": ["precision@"], "thresholds": ["5_abs"]},
    )
    p = _eval_row(engine, model_id, "precision@", "5_abs")
    assert p["num_labeled"] == 0
    assert p["value"] is None


# ----------------------------------------------- live telemetry (read-dashboard §4)


def _link_model_to_run(pool, model_id):
    """Create a run row and point the model's ``run_id`` at it; returns run_id (str).

    ``_seed_model`` leaves ``models.run_id`` null (no run); the evaluation NOTIFY is
    only emitted when a run owns the model, so wire one up for the emit-path test."""
    with pool.connection() as conn:
        run_id = conn.execute(
            "insert into triage.runs (experiment_hash, profile, status) "
            "values ('exp1', 'local', 'started') returning run_id"
        ).fetchone()["run_id"]
        conn.execute(
            "update triage.models set run_id = %(r)s where model_id = %(m)s",
            {"r": run_id, "m": model_id},
        )
    return str(run_id)


def test_evaluate_in_db_emits_evaluation_completed(greenfield_engine):
    """evaluate_in_db emits evaluation/completed on the run_progress channel for a
    model owned by a run, on the same COMMIT as the evaluation rows."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)
    run_id = _link_model_to_run(engine, model_id)

    listener = engine.getconn()
    listener.execute("listen run_progress")
    listener.commit()
    try:
        evaluate_in_db(
            engine,
            model_id,
            AS_OF_DATE,
            LABEL_TIMESPAN,
            metric_config={"metrics": ["precision@"], "thresholds": ["5_abs"]},
        )
        payloads = [
            json.loads(note.payload)
            for note in listener.notifies(timeout=5.0, stop_after=1)
        ]
    finally:
        engine.putconn(listener)

    assert payloads == [{"run_id": run_id, "kind": "evaluation", "status": "completed"}]


def test_evaluate_in_db_no_run_does_not_emit_or_error(greenfield_engine):
    """A model with no owning run (run_id null) evaluates fine and emits nothing —
    the NOTIFY is guarded on a non-null run_id."""
    engine = greenfield_engine
    model_id = _seed_model(engine)  # leaves models.run_id null
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)

    listener = engine.getconn()
    listener.execute("listen run_progress")
    listener.commit()
    try:
        written = evaluate_in_db(
            engine,
            model_id,
            AS_OF_DATE,
            LABEL_TIMESPAN,
            metric_config={"metrics": ["precision@"], "thresholds": ["5_abs"]},
        )
        payloads = [
            json.loads(note.payload)
            for note in listener.notifies(timeout=1.0, stop_after=1)
        ]
    finally:
        engine.putconn(listener)

    assert written == 1  # evaluation still happened
    assert payloads == []  # but no NOTIFY (no run owns the model)


def test_evaluate_in_db_no_listener_is_safe(greenfield_engine):
    """evaluate_in_db with a run-owned model but NO listener must not error."""
    engine = greenfield_engine
    model_id = _seed_model(engine)
    _seed_predictions_and_labels(engine, model_id, SCORES, LABELS, ENTITY_IDS)
    _link_model_to_run(engine, model_id)

    written = evaluate_in_db(
        engine,
        model_id,
        AS_OF_DATE,
        LABEL_TIMESPAN,
        metric_config={"metrics": ["precision@"], "thresholds": ["5_abs"]},
    )
    assert written == 1


# ------------------------------------------------------------------- migration


def test_0002_downgrade_then_reupgrade(db_url, db_pool):
    """0002 downgrade drops the functions + type cleanly, and re-upgrade
    rebuilds them (no leftover objects blocking the re-create)."""
    upgrade_db(dburl=db_url, revision="head")

    def fn_count(conn):
        return conn.execute(
            "select count(*) as n from pg_proc p "
            "join pg_namespace n on n.oid = p.pronamespace "
            "where n.nspname = 'triage'"
        ).fetchone()["n"]

    with db_pool.connection() as conn:
        assert fn_count(conn) > 0  # functions exist after head

    # downgrade 0002 -> 0001 removes the functions + composite type
    downgrade_db(dburl=db_url, revision="0001_initial_triage_schema")
    with db_pool.connection() as conn:
        assert fn_count(conn) == 0
        # the base schema from 0001 survives
        assert (
            conn.execute("select to_regclass('triage.evaluations') as r").fetchone()[
                "r"
            ]
            is not None
        )

    # re-upgrade rebuilds them
    upgrade_db(dburl=db_url, revision="head")
    with db_pool.connection() as conn:
        assert fn_count(conn) > 0
