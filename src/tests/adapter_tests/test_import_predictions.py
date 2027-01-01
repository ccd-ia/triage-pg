"""Importing the scores of a model triage-pg did not train (#84).

Each test seeds the orchestration fixture's Experiment with ``run_experiment`` (three splits,
one test date each, six customers), then imports a file of ``entity_id, as_of_date, score``
against it. The imported scores must land on the Experiment's own Cohort, labels and splits,
so every reader of ``triage.predictions`` and ``triage.evaluations`` treats them like a
trained model's.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

import polars as pl
import pytest
from typer.testing import CliRunner

import triage.cli as cli
from tests.adapter_tests.test_run_orchestration import (
    _CUSTOMERS,
    _LABELS,
    LABEL_TIMESPAN,
    _experiment_config,
    _seed_source,
)
from triage.adapters.forward import predict_forward
from triage.adapters.import_predictions import (
    EXTERNAL_PREFIX,
    ImportRefused,
    Split,
    assign_splits,
    import_predictions,
    read_scores,
)
from triage.adapters.retrain import retrain
from triage.adapters.run import run_experiment
from triage.diagnostics.structure import model_structure
from triage.profiles.storage import LocalStorage

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(output: str) -> str:
    return " ".join(_ANSI.sub("", output).split())


@pytest.fixture
def experiment(db_pool_greenfield, tmp_path) -> dict[str, Any]:
    """The Experiment after one Run: its hash, the Run, its test dates and storage root."""
    engine = db_pool_greenfield
    _seed_source(engine)
    storage = str(tmp_path / "store")
    result = run_experiment(
        engine,
        _experiment_config(),
        storage=LocalStorage(),
        storage_root=storage,
        random_seed=42,
    )
    with engine.connection() as conn:
        test_dates = [
            r["as_of_date"]
            for r in conn.execute(
                "select distinct as_of_date from triage.predictions"
                " where split_kind = 'test' order by 1"
            ).fetchall()
        ]
    return {
        "engine": engine,
        "hash": result.experiment_hash,
        "run_id": result.runs[0].run_id,
        "test_dates": test_dates,
        "storage": storage,
    }


def _scores(
    test_dates: list[date], entities: list[int] | None = None, flip: bool = False
) -> pl.DataFrame:
    """One row per customer and test date; the score is the label (or 1 - label)."""
    rows = [
        {
            "entity_id": e,
            "as_of_date": d,
            "score": (1.0 - _LABELS[e]) if flip else _LABELS[e],
        }
        for d in test_dates
        for e in (entities or _CUSTOMERS)
    ]
    return pl.DataFrame(rows)


def _count(engine, sql: str, params: dict[str, Any] | None = None) -> int:
    with engine.connection() as conn:
        return conn.execute(sql, params or {}).fetchone()["n"]


def _state(engine) -> tuple[int, int, int, int]:
    """Row counts an import must not change when it is refused."""
    return (
        _count(engine, "select count(*) as n from triage.runs"),
        _count(engine, "select count(*) as n from triage.models"),
        _count(engine, "select count(*) as n from triage.predictions"),
        _count(engine, "select count(*) as n from triage.artifacts"),
    )


# ------------------------------------------------------------------------- the import


def test_an_import_registers_one_model_per_split_on_the_experiments_matrices(
    experiment,
):
    engine = experiment["engine"]
    result = import_predictions(
        engine, experiment["hash"], "Oracle", _scores(experiment["test_dates"])
    )

    assert result.model_type == EXTERNAL_PREFIX + "Oracle"
    assert result.num_predictions == 18
    assert len(result.model_ids) == 3
    assert result.reference_run_id == experiment["run_id"]
    assert [d.as_of_date for d in result.dates] == experiment["test_dates"]
    assert all(d.n_scored == 6 and d.n_cohort == 6 for d in result.dates)

    with engine.connection() as conn:
        group = conn.execute(
            "select model_type, hyperparameters, feature_list from triage.model_groups"
            " where model_group_id = %(g)s",
            {"g": result.model_group_id},
        ).fetchone()
        imported = conn.execute(
            "select m.model_id, m.train_end_time, m.training_label_timespan,"
            "       m.artifact_uri, m.train_matrix_uuid, a.status, a.kind"
            " from triage.models m join triage.artifacts a on a.artifact_id = m.model_hash"
            " where m.model_group_id = %(g)s order by m.train_end_time",
            {"g": result.model_group_id},
        ).fetchall()
        trained = conn.execute(
            "select train_end_time, training_label_timespan, train_matrix_uuid"
            " from triage.models where run_id = %(r)s order by train_end_time",
            {"r": experiment["run_id"]},
        ).fetchall()
        run = conn.execute(
            "select purpose, status, experiment_hash, plan from triage.runs"
            " where run_id = %(r)s",
            {"r": result.run_id},
        ).fetchone()
        # every imported prediction carries the test matrix of its split in the reference
        # Run, which is what pins the Experiment's labels artifact for evaluation
        own = conn.execute(
            "select distinct p.as_of_date, p.matrix_uuid from triage.predictions p"
            " where p.model_id = any(%(m)s) order by 1",
            {"m": result.model_ids},
        ).fetchall()
        reference = conn.execute(
            "select distinct p.as_of_date, p.matrix_uuid from triage.predictions p"
            " join triage.models m using (model_id)"
            " where m.run_id = %(r)s and p.split_kind = 'test' order by 1",
            {"r": experiment["run_id"]},
        ).fetchall()

    assert group["model_type"] == "external.Oracle"
    assert group["hyperparameters"] == {} and group["feature_list"] == []
    assert [
        (m["train_end_time"], m["training_label_timespan"], m["train_matrix_uuid"])
        for m in imported
    ] == [
        (t["train_end_time"], t["training_label_timespan"], t["train_matrix_uuid"])
        for t in trained
    ]
    assert all(m["artifact_uri"] is None for m in imported)
    assert {(m["status"], m["kind"]) for m in imported} == {("built", "model")}
    assert (run["purpose"], run["status"]) == ("import", "completed")
    assert run["experiment_hash"] == experiment["hash"]
    assert run["plan"]["n_models"] == 3
    assert run["plan"]["attempt"]["imported"]["model_group"] == "Oracle"
    assert own == reference


def test_the_imported_models_are_evaluated_like_the_trained_ones(experiment):
    """The trained model's own scores, imported again, give its evaluation values."""
    engine = experiment["engine"]
    with engine.connection() as conn:
        copied = conn.execute(
            "select p.entity_id, p.as_of_date, p.score from triage.predictions p"
            " join triage.models m using (model_id)"
            " where m.run_id = %(r)s and p.split_kind = 'test'",
            {"r": experiment["run_id"]},
        ).fetchall()
    result = import_predictions(
        engine, experiment["hash"], "Copy", pl.DataFrame(copied)
    )

    def evaluations(where: str, params: dict[str, Any]) -> list[tuple[Any, ...]]:
        with engine.connection() as conn:
            return [
                (
                    r["as_of_date"],
                    r["metric"],
                    r["parameter"],
                    r["value"],
                    r["num_labeled"],
                    r["num_positive"],
                )
                for r in conn.execute(
                    "select e.as_of_date, e.metric, e.parameter, e.value, e.num_labeled,"
                    "       e.num_positive"
                    " from triage.evaluations e join triage.models m using (model_id)"
                    f" where {where} order by 1, 2, 3",
                    params,
                ).fetchall()
            ]

    of_copy = evaluations("m.model_id = any(%(m)s)", {"m": result.model_ids})
    of_trained = evaluations("m.run_id = %(r)s", {"r": experiment["run_id"]})
    assert of_copy and of_copy == of_trained
    assert result.num_evaluations == len(of_copy)

    # the group readers see the imported group: one current model per split, on the board
    with engine.connection() as conn:
        current = conn.execute(
            "select count(*) as n from triage.current_models"
            " where model_group_id = %(g)s and experiment_hash = %(h)s",
            {"g": result.model_group_id, "h": experiment["hash"]},
        ).fetchone()["n"]
        board = conn.execute(
            "select count(*) as n from triage.leaderboard where model_group_id = %(g)s",
            {"g": result.model_group_id},
        ).fetchone()["n"]
        coverage = conn.execute(
            "select coverage from triage.model_group_coverage(%(h)s)"
            " where model_group_id = %(g)s",
            {"h": experiment["hash"], "g": result.model_group_id},
        ).fetchone()["coverage"]
    assert current == 3
    assert board == len(of_copy)
    assert coverage == 1.0


def test_declared_parameters_enter_the_group_identity(experiment):
    engine = experiment["engine"]
    scores = _scores(experiment["test_dates"])
    small = import_predictions(
        engine, experiment["hash"], "Kumo", scores, parameters={"size": "small"}
    )
    large = import_predictions(
        engine, experiment["hash"], "Kumo", scores, parameters={"size": "large"}
    )
    assert small.model_group_id != large.model_group_id
    with engine.connection() as conn:
        stored = conn.execute(
            "select hyperparameters from triage.model_groups where model_group_id = %(g)s",
            {"g": large.model_group_id},
        ).fetchone()["hyperparameters"]
    assert stored == {"size": "large"}


# --------------------------------------------------------------- what an import refuses


def test_a_row_outside_the_cohort_is_refused_and_nothing_is_written(experiment):
    engine = experiment["engine"]
    before = _state(engine)
    scores = pl.concat(
        [
            _scores(experiment["test_dates"]),
            pl.DataFrame(
                [
                    {
                        "entity_id": 99,
                        "as_of_date": experiment["test_dates"][0],
                        "score": 0.5,
                    }
                ]
            ),
        ]
    )
    with pytest.raises(
        ImportRefused, match=r"1 row\(s\).*not in the Experiment's Cohort"
    ):
        import_predictions(engine, experiment["hash"], "Oracle", scores)
    assert _state(engine) == before


def test_a_date_that_is_no_test_date_is_refused(experiment):
    engine = experiment["engine"]
    before = _state(engine)
    scores = _scores([date(2013, 1, 1)])  # a train-only as_of_date of the Experiment
    with pytest.raises(ImportRefused, match="2013-01-01.*not a test as_of_date"):
        import_predictions(engine, experiment["hash"], "Oracle", scores)
    assert _state(engine) == before


def test_a_duplicated_row_is_refused(experiment):
    scores = _scores(experiment["test_dates"])
    with pytest.raises(ImportRefused, match="more than one score"):
        import_predictions(
            experiment["engine"],
            experiment["hash"],
            "Oracle",
            pl.concat([scores, scores.head(1)]),
        )


@pytest.mark.parametrize(
    ("frame", "message"),
    [
        (pl.DataFrame({"entity_id": [1], "as_of_date": [date(2014, 1, 1)]}), "score"),
        (
            pl.DataFrame(
                {"entity_id": ["a"], "as_of_date": [date(2014, 1, 1)], "score": [0.1]}
            ),
            "entity_id",
        ),
        (
            pl.DataFrame(
                {"entity_id": [1], "as_of_date": ["not a date"], "score": [0.1]}
            ),
            "as_of_date",
        ),
        (
            pl.DataFrame(
                {"entity_id": [1], "as_of_date": [date(2014, 1, 1)], "score": ["x"]}
            ),
            "score",
        ),
    ],
)
def test_a_file_of_the_wrong_shape_is_refused(experiment, frame, message):
    with pytest.raises(ImportRefused, match=message):
        import_predictions(experiment["engine"], experiment["hash"], "Oracle", frame)


@pytest.mark.parametrize("name", ["", "has space", "dotted.name", "9lives", "ü"])
def test_a_model_group_name_is_one_word(experiment, name):
    with pytest.raises(ImportRefused, match="model group name"):
        import_predictions(
            experiment["engine"],
            experiment["hash"],
            name,
            _scores(experiment["test_dates"]),
        )


def test_an_unknown_experiment_is_refused(db_pool_greenfield):
    with pytest.raises(ImportRefused, match="no Experiment"):
        import_predictions(
            db_pool_greenfield, "f" * 64, "Oracle", _scores([date(2014, 1, 1)])
        )


# ------------------------------------------------------- missing rows, abstentions, re-imports


def test_missing_cohort_rows_are_reported_and_lower_coverage(experiment):
    engine = experiment["engine"]
    result = import_predictions(
        engine,
        experiment["hash"],
        "Partial",
        _scores(experiment["test_dates"], entities=[1, 2, 3, 4]),
    )
    assert all(d.n_scored == 4 and d.n_cohort == 6 for d in result.dates)
    with engine.connection() as conn:
        coverage = conn.execute(
            "select coverage from triage.model_group_coverage(%(h)s)"
            " where model_group_id = %(g)s",
            {"h": experiment["hash"], "g": result.model_group_id},
        ).fetchone()["coverage"]
    assert coverage == pytest.approx(4 / 6)


def test_require_complete_refuses_missing_cohort_rows(experiment):
    engine = experiment["engine"]
    before = _state(engine)
    with pytest.raises(ImportRefused, match="2 of the 6 Cohort row"):
        import_predictions(
            engine,
            experiment["hash"],
            "Partial",
            _scores(experiment["test_dates"], entities=[1, 2, 3, 4]),
            require_complete=True,
        )
    assert _state(engine) == before


def test_a_null_or_non_finite_score_is_an_abstention(experiment):
    engine = experiment["engine"]
    scores = _scores(experiment["test_dates"]).with_columns(
        pl.when(pl.col("entity_id") == 6)
        .then(float("nan"))
        .when(pl.col("entity_id") == 5)
        .then(None)
        .otherwise(pl.col("score"))
        .alias("score")
    )
    result = import_predictions(engine, experiment["hash"], "Shy", scores)
    assert result.num_predictions == 12
    assert all(d.n_scored == 4 and d.n_abstained == 2 for d in result.dates)


def test_a_second_import_appends_and_the_latest_scores_are_evaluated(experiment):
    engine = experiment["engine"]
    dates = experiment["test_dates"]
    first = import_predictions(engine, experiment["hash"], "Oracle", _scores(dates))
    second = import_predictions(
        engine, experiment["hash"], "Oracle", _scores(dates, flip=True)
    )

    assert second.model_ids == first.model_ids
    assert second.model_group_id == first.model_group_id
    assert second.run_id != first.run_id
    stored = _count(
        engine,
        "select count(*) as n from triage.predictions where model_id = any(%(m)s)",
        {"m": first.model_ids},
    )
    assert stored == 36  # append-only (ADR-0006): two batches of 18
    with engine.connection() as conn:
        auc = {
            r["value"]
            for r in conn.execute(
                "select value from triage.evaluations where model_id = any(%(m)s)"
                " and metric = 'auc_roc'",
                {"m": first.model_ids},
            ).fetchall()
        }
        owner = {
            str(r["run_id"])
            for r in conn.execute(
                "select run_id from triage.models where model_id = any(%(m)s)",
                {"m": first.model_ids},
            ).fetchall()
        }
    assert auc == {0.0}  # the flipped scores rank every positive last
    # the models stay with the Run that first imported them; the second Run reuses them
    assert owner == {first.run_id}
    assert _current(engine, experiment["hash"], first.model_group_id) == 3
    assert (
        _count(
            engine,
            "select count(*) as n from triage.run_artifacts ra"
            " join triage.models m on m.model_hash = ra.artifact_id"
            " where ra.run_id = %(r)s and m.model_id = any(%(m)s)",
            {"r": second.run_id, "m": first.model_ids},
        )
        == 3
    )


def test_a_second_import_that_drops_scored_rows_is_refused(experiment):
    engine = experiment["engine"]
    dates = experiment["test_dates"]
    import_predictions(engine, experiment["hash"], "Oracle", _scores(dates))
    before = _state(engine)
    with pytest.raises(ImportRefused, match="6 row.*keep the score of the earlier"):
        import_predictions(
            engine,
            experiment["hash"],
            "Oracle",
            _scores(dates, entities=[1, 2, 3, 4]),
        )
    assert _state(engine) == before


# ------------------------------------------------------------------- rows to splits


_SPLITS = [
    Split(
        train_end_time=date(2013, 1, 1),
        training_label_timespan="6 mons",
        test_label_timespan="6 mons",
        test_dates=(date(2013, 7, 1), date(2014, 1, 1)),
        train_matrix_artifact_id="train-a",
        test_matrix_artifact_id="test-a",
        train_matrix_uuid="00000000-0000-0000-0000-00000000000a",
        test_matrix_uuid="00000000-0000-0000-0000-0000000000aa",
    ),
    Split(
        train_end_time=date(2013, 7, 1),
        training_label_timespan="6 mons",
        test_label_timespan="6 mons",
        test_dates=(date(2014, 1, 1), date(2014, 7, 1)),
        train_matrix_artifact_id="train-b",
        test_matrix_artifact_id="test-b",
        train_matrix_uuid="00000000-0000-0000-0000-00000000000b",
        test_matrix_uuid="00000000-0000-0000-0000-0000000000bb",
    ),
]


def test_a_date_in_one_split_needs_no_train_end_time():
    frame = pl.DataFrame(
        {
            "entity_id": [1, 1],
            "as_of_date": [date(2013, 7, 1), date(2014, 7, 1)],
            "score": [0.1, 0.2],
        }
    )
    assigned = assign_splits(frame, _SPLITS)
    assert assigned.get_column("train_end_time").to_list() == [
        date(2013, 1, 1),
        date(2013, 7, 1),
    ]


def test_a_date_two_splits_test_needs_the_train_end_time_column():
    frame = pl.DataFrame(
        {"entity_id": [1], "as_of_date": [date(2014, 1, 1)], "score": [0.1]}
    )
    with pytest.raises(ImportRefused, match="2014-01-01.*train_end_time"):
        assign_splits(frame, _SPLITS)

    named = frame.with_columns(pl.lit(date(2013, 7, 1)).alias("train_end_time"))
    assert assign_splits(named, _SPLITS).height == 1

    wrong = frame.with_columns(pl.lit(date(2012, 1, 1)).alias("train_end_time"))
    with pytest.raises(ImportRefused, match="2012-01-01"):
        assign_splits(wrong, _SPLITS)


# ------------------------------------------------- what needs the fitted estimator refuses


def test_the_commands_that_need_the_fitted_estimator_refuse_an_imported_model(
    experiment,
):
    engine = experiment["engine"]
    result = import_predictions(
        engine, experiment["hash"], "Oracle", _scores(experiment["test_dates"])
    )
    model_id = result.model_ids[-1]
    why = "was imported.*no fitted estimator"

    with pytest.raises(ValueError, match=why):
        model_structure(engine, model_id, 2)
    with pytest.raises(ValueError, match=why):
        predict_forward(engine, model_id, date(2014, 12, 1))
    with pytest.raises(ValueError, match=why):
        retrain(
            engine,
            result.model_group_id,
            date(2014, 12, 1),
            storage_dir=experiment["storage"],
        )
    # nothing was started for the refused forward score or retrain
    assert (
        _count(
            engine,
            "select count(*) as n from triage.runs"
            " where purpose in ('forward_score', 'retrain')",
        )
        == 0
    )


# ------------------------------------------------------------------------------ the CLI


@pytest.fixture
def triage(db_url, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no database.yaml or .env here: DATABASE_URL wins

    def run(*args: str, code: int = 0):
        result = CliRunner().invoke(
            cli.app,
            list(args),
            env={"DATABASE_URL": db_url, "COLUMNS": "160"},
            catch_exceptions=False,
        )
        assert result.exit_code == code, result.output
        return _plain(result.output)

    return run


def test_the_command_imports_a_parquet_file(experiment, triage, tmp_path):
    path = tmp_path / "oracle.parquet"
    _scores(experiment["test_dates"]).write_parquet(path)

    out = triage(
        "import-predictions",
        str(path),
        "--experiment",
        experiment["hash"][:12],
        "--model-group",
        "Oracle",
        "--param",
        "size=small",
    )
    assert "18 prediction(s)" in out
    assert "external.Oracle" in out
    assert "3 model(s)" in out

    # the readers that take only scores and labels read it like any other model
    model_id = _count(
        experiment["engine"],
        "select max(m.model_id) as n from triage.models m"
        " join triage.model_groups g using (model_group_id)"
        " where g.model_type = 'external.Oracle'",
    )
    # the board lists a group by the last word of its model_type
    assert " Oracle precision@" in triage("leaderboard", experiment["hash"][:12])
    assert "Oracle" in triage("model", "show", str(model_id))
    refused = triage("postmodel", "structure", str(model_id), code=2)
    assert "was imported" in refused and "no fitted estimator" in refused
    refused = triage("score", str(model_id), "2014-12-01", code=2)
    assert "was imported" in refused


def test_the_command_reads_a_sql_file_and_the_experiments_config(
    experiment, triage, tmp_path
):
    """``--config`` gives the import the Experiment's own evaluation block."""
    import yaml

    engine = experiment["engine"]
    with engine.connection() as conn:
        conn.execute(
            "create table external_scores as"
            " select p.entity_id, p.as_of_date, p.score from triage.predictions p"
            " where p.split_kind = 'test'"
        )
    query = tmp_path / "scores.sql"
    query.write_text("select entity_id, as_of_date, score from external_scores")
    config = _experiment_config()
    config["evaluation"] = {"metrics": ["precision@"], "thresholds": ["2_abs"]}
    config_path = tmp_path / "experiment.yaml"
    config_path.write_text(yaml.safe_dump(config))

    out = triage(
        "import-predictions",
        str(query),
        "--config",
        str(config_path),
        "--model-group",
        "FromSql",
        "--json",
    )
    payload = json.loads(out[out.index("{") :])
    assert payload["experiment_hash"] == experiment["hash"]
    assert payload["num_predictions"] == 18
    with engine.connection() as conn:
        evaluated = {
            (r["metric"], r["parameter"])
            for r in conn.execute(
                "select distinct metric, parameter from triage.evaluations"
                " where model_id = any(%(m)s)",
                {"m": payload["model_ids"]},
            ).fetchall()
        }
    assert evaluated == {("precision@", "2_abs")}


def test_the_command_refuses_a_config_of_another_experiment(
    experiment, triage, tmp_path
):
    import yaml

    path = tmp_path / "oracle.parquet"
    _scores(experiment["test_dates"]).write_parquet(path)
    config = _experiment_config()
    config["label_config"] = {"query": config["label_config"]["query"] + " -- other"}
    config_path = tmp_path / "experiment.yaml"
    config_path.write_text(yaml.safe_dump(config))

    out = triage(
        "import-predictions",
        str(path),
        "--experiment",
        experiment["hash"],
        "--config",
        str(config_path),
        "--model-group",
        "Oracle",
        code=1,
    )
    assert "describes Experiment" in out and "not" in out


def test_read_scores_refuses_a_sql_file_that_writes(experiment, tmp_path):
    engine = experiment["engine"]
    with engine.connection() as conn:
        conn.execute(
            "create function wipe() returns bigint language sql as"
            " 'delete from triage.predictions returning 1::bigint'"
        )
    query = tmp_path / "scores.sql"
    query.write_text(
        "select wipe() as entity_id, date '2014-01-01' as as_of_date, 0.5 as score"
    )
    with pytest.raises(Exception, match="read-only"):
        read_scores(engine, query)
    query.write_text("select 1 as entity_id; delete from triage.predictions")
    with pytest.raises(ImportRefused, match="single SELECT"):
        read_scores(engine, query)
    assert (
        _count(experiment["engine"], "select count(*) as n from triage.predictions") > 0
    )


# ------------------------------------------------ the readers, and the schema revision


def test_the_readers_of_scores_and_labels_accept_an_imported_model(
    experiment, triage, tmp_path
):
    """What #84 asked for: evaluation, audition and the diagnostics read an imported
    model without a change. The crosstabs and the error trees describe its list with
    the features of the reference Run's test matrix."""
    engine = experiment["engine"]
    result = import_predictions(
        engine, experiment["hash"], "Oracle", _scores(experiment["test_dates"])
    )
    model = str(result.model_ids[-1])
    group = str(result.model_group_id)
    with engine.connection() as conn:
        trained = conn.execute(
            "select model_id, model_group_id from triage.models"
            " where model_group_id <> %(g)s order by model_id desc limit 1",
            {"g": result.model_group_id},
        ).fetchone()
    other, other_group = str(trained["model_id"]), str(trained["model_group_id"])
    h = experiment["hash"][:12]

    for command in (
        ("models", h),
        ("models", h, "--group", group),
        ("model", "show", model),
        ("model", "curve", model),
        ("audition", h),
        ("audition", h, "--common-rows"),
        ("postmodel", "crosstabs", model, "-p", "2_abs"),
        ("postmodel", "error-tree", model, "-p", "2_abs"),
        ("postmodel", "error-rules", model),
        ("postmodel", "error-recurrence", group),
        ("postmodel", "compare", model, other, "-p", "2_abs"),
        ("postmodel", "compare-rows", h),
        ("postmodel", "near-miss", model, "-p", "2_abs"),
        ("postmodel", "prototypes", model, "-p", "2_abs"),
        ("plot", "curve", model, "-o", str(tmp_path / "curve.svg")),
        ("plot", "scores", model, "-o", str(tmp_path / "scores.svg")),
        ("plot", "calibration", model, "-o", str(tmp_path / "calibration.svg")),
        (
            "plot",
            "overlap",
            group,
            other_group,
            "-p",
            "2_abs",
            "-o",
            str(tmp_path / "o.svg"),
        ),
        ("status",),
        ("runs", "list"),
        ("experiment", "show", h),
        ("gc",),
        ("reset", "--experiment", h),
    ):
        triage(*command)

    # an imported group has no feature importances: nothing was fitted here
    assert "no feature importances" in triage("postmodel", "importance", group, code=1)


def test_the_downgrade_of_0045_refuses_while_an_import_run_exists(experiment, db_url):
    from triage.component.results_schema import downgrade_db, upgrade_db

    engine = experiment["engine"]

    def insert_import_run() -> None:
        with engine.connection() as conn:
            conn.execute(
                "insert into triage.runs (profile, status, purpose)"
                " values ('local', 'completed', 'import')"
            )

    insert_import_run()
    with pytest.raises(Exception, match="1 import Run"):
        downgrade_db(dburl=db_url, revision="0044_squared_error_underflow")

    with engine.connection() as conn:
        conn.execute("delete from triage.runs where purpose = 'import'")
    downgrade_db(dburl=db_url, revision="0044_squared_error_underflow")
    with pytest.raises(Exception, match="runs_purpose_check"):
        insert_import_run()
    upgrade_db(dburl=db_url, revision="head")
    insert_import_run()


# --------------------------------------------- review of 2026-12-31: six findings


def _auc(engine, model_ids: list[int]) -> set[float]:
    with engine.connection() as conn:
        return {
            r["value"]
            for r in conn.execute(
                "select value from triage.evaluations where model_id = any(%(m)s)"
                " and metric = 'auc_roc'",
                {"m": model_ids},
            ).fetchall()
        }


def _current(engine, experiment_hash: str, model_group_id: int) -> int:
    return _count(
        engine,
        "select count(*) as n from triage.current_models"
        " where experiment_hash = %(h)s and model_group_id = %(g)s",
        {"h": experiment_hash, "g": model_group_id},
    )


def test_two_experiments_on_the_same_matrices_do_not_share_an_imported_model(
    experiment,
):
    """Two configs that write one temporal key as a scalar and as a list are two
    Experiments (the hash reads the config as written) on the same matrices (a matrix
    hashes the canonical form). An import into the second must not take the first's
    models."""
    engine = experiment["engine"]
    dates = experiment["test_dates"]
    config = _experiment_config()
    config["temporal_config"] = {
        **config["temporal_config"],
        "label_timespans": [LABEL_TIMESPAN],
    }
    other = run_experiment(
        engine,
        config,
        storage=LocalStorage(),
        storage_root=experiment["storage"],
        random_seed=42,
    ).experiment_hash
    assert other != experiment["hash"]

    first = import_predictions(engine, experiment["hash"], "Oracle", _scores(dates))
    second = import_predictions(engine, other, "Oracle", _scores(dates, flip=True))

    # the premise: both imports were registered on the same train matrices
    with engine.connection() as conn:
        trains = [
            {
                r["train_matrix_uuid"]
                for r in conn.execute(
                    "select train_matrix_uuid from triage.models"
                    " where model_id = any(%(m)s)",
                    {"m": ids},
                ).fetchall()
            }
            for ids in (first.model_ids, second.model_ids)
        ]
    assert trains[0] == trains[1]

    assert not set(first.model_ids) & set(second.model_ids)
    assert _current(engine, experiment["hash"], first.model_group_id) == 3
    assert _current(engine, other, second.model_group_id) == 3
    assert _auc(engine, first.model_ids) == {1.0}
    assert _auc(engine, second.model_ids) == {0.0}
    for ids in (first.model_ids, second.model_ids):
        assert (
            _count(
                engine,
                "select count(*) as n from triage.predictions"
                " where model_id = any(%(m)s)",
                {"m": ids},
            )
            == 18
        )


def _fail_on_the_second_split(monkeypatch) -> None:
    import triage.adapters.import_predictions as module

    real = module.evaluate_dates
    calls = {"n": 0}

    def failing(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("evaluation failed on the second split")
        return real(*args, **kwargs)

    monkeypatch.setattr(module, "evaluate_dates", failing)


def test_a_failed_import_writes_nothing_but_its_failed_run(experiment, monkeypatch):
    engine = experiment["engine"]
    before = _state(engine)
    groups = _count(engine, "select count(*) as n from triage.model_groups")
    _fail_on_the_second_split(monkeypatch)

    with pytest.raises(RuntimeError, match="second split"):
        import_predictions(
            engine, experiment["hash"], "Oracle", _scores(experiment["test_dates"])
        )

    runs, *rest = _state(engine)
    assert (runs, *rest) == (before[0] + 1, *before[1:])
    assert _count(engine, "select count(*) as n from triage.model_groups") == groups
    with engine.connection() as conn:
        failed = conn.execute(
            "select status, error from triage.runs where purpose = 'import'"
        ).fetchall()
    assert [(r["status"], r["error"]) for r in failed] == [
        ("failed", "evaluation failed on the second split")
    ]


def test_a_failed_second_import_leaves_the_first_one_current(experiment, monkeypatch):
    engine = experiment["engine"]
    dates = experiment["test_dates"]
    first = import_predictions(engine, experiment["hash"], "Oracle", _scores(dates))
    _fail_on_the_second_split(monkeypatch)

    with pytest.raises(RuntimeError, match="second split"):
        import_predictions(
            engine, experiment["hash"], "Oracle", _scores(dates, flip=True)
        )

    assert (
        _count(
            engine,
            "select count(*) as n from triage.predictions where model_id = any(%(m)s)",
            {"m": first.model_ids},
        )
        == 18
    )
    assert _auc(engine, first.model_ids) == {1.0}
    assert _current(engine, experiment["hash"], first.model_group_id) == 3


@pytest.mark.parametrize("how", ["a date with no score", "a split left out"])
def test_a_second_import_scores_every_date_the_first_one_did(experiment, how):
    engine = experiment["engine"]
    dates = experiment["test_dates"]
    import_predictions(engine, experiment["hash"], "Oracle", _scores(dates))
    before = _state(engine)
    if how == "a split left out":
        scores = _scores(dates[1:], flip=True)
    else:
        scores = _scores(dates, flip=True).with_columns(
            pl.when(pl.col("as_of_date") == dates[0])
            .then(None)
            .otherwise(pl.col("score"))
            .alias("score")
        )
    with pytest.raises(ImportRefused, match="6 row.*keep the score of the earlier"):
        import_predictions(engine, experiment["hash"], "Oracle", scores)
    assert _state(engine) == before


def test_a_second_import_leaves_no_row_computed_from_the_earlier_scores(
    experiment, triage
):
    """The first import evaluates at the config's cut and gets crosstabs; the second
    brings other scores and no config. No evaluation, bias row or persisted diagnostic
    of the first scores may stay."""
    engine = experiment["engine"]
    dates = experiment["test_dates"]
    config = _experiment_config()
    config["evaluation"] = {"metrics": ["precision@"], "thresholds": ["2_abs"]}
    first = import_predictions(
        engine, experiment["hash"], "Oracle", _scores(dates), experiment_config=config
    )
    triage("postmodel", "crosstabs", str(first.model_ids[-1]), "-p", "2_abs")
    stored = "select count(*) as n from triage.crosstabs where model_id = any(%(m)s)"
    assert _count(engine, stored, {"m": first.model_ids}) > 0

    second = import_predictions(
        engine, experiment["hash"], "Oracle", _scores(dates, flip=True)
    )

    assert second.model_ids == first.model_ids
    with engine.connection() as conn:
        evaluated = {
            (r["metric"], r["parameter"])
            for r in conn.execute(
                "select distinct metric, parameter from triage.evaluations"
                " where model_id = any(%(m)s)",
                {"m": first.model_ids},
            ).fetchall()
        }
    assert ("precision@", "2_abs") not in evaluated
    assert ("auc_roc", "") in evaluated
    assert _auc(engine, first.model_ids) == {0.0}
    assert _count(engine, stored, {"m": first.model_ids}) == 0


def test_a_sql_source_whose_first_rows_have_no_score(experiment, tmp_path):
    """150 rows, the first 120 without a score: a type read from the first rows only
    would be wrong for the rest."""
    query = tmp_path / "scores.sql"
    query.write_text(
        "select g::bigint as entity_id, date '2014-01-01' as as_of_date,"
        " case when g > 120 then 0.5::float8 end as score"
        " from generate_series(1, 150) as g order by g"
    )
    frame = read_scores(experiment["engine"], query)
    assert frame.height == 150
    assert frame.get_column("score").null_count() == 120
    assert frame.schema["score"] == pl.Float64


def test_a_parameter_value_is_kept_as_written():
    """3.10 and 3.1 are two library versions, so two model groups."""
    assert cli._import_parameters(["library_version=3.10", "size=3", "eps=1e3"]) == {
        "library_version": "3.10",
        "size": "3",
        "eps": "1e3",
    }
    assert cli._import_parameters(["library_version=3.1"]) != cli._import_parameters(
        ["library_version=3.10"]
    )
