"""Tests for GC roots, liveness, collect, and purge (ADR-0017)."""

import pytest
from psycopg import IntegrityError

from triage.artifacts import (
    FEATURE_GROUP_OUTPUT_REF,
    archive_experiment,
    begin_artifact,
    cache_hit,
    collect,
    delete_outputs,
    gc_candidates,
    get_artifact,
    mark_built,
    purge,
    record_use,
)
from triage.component.results_schema import upgrade_db
from triage.derivation import derive

PINS = {"events": "v1"}


@pytest.fixture
def triage_db(db_url, db_pool):
    upgrade_db(dburl=db_url)
    return db_pool


def make_experiment(pool, experiment_hash="exp1"):
    with pool.connection() as conn:
        conn.execute(
            """
                insert into triage.experiments (experiment_hash, config, problem_type)
                values (%(hash)s, '{}', 'classification')
                """,
            {"hash": experiment_hash},
        )
    return experiment_hash


def make_run(pool, experiment_hash=None):
    with pool.connection() as conn:
        return str(
            conn.execute(
                """
                    insert into triage.runs (experiment_hash, profile)
                    values (%(hash)s, 'local') returning run_id
                    """,
                {"hash": experiment_hash},
            ).fetchone()["run_id"]
        )


def build(pool, derivation, kind, config, parents=()):
    begin_artifact(pool, derivation, kind, config, source_pins=PINS, parents=parents)
    mark_built(pool, derivation.id)
    return derivation


def make_model_row(pool, model_artifact_id):
    with pool.connection() as conn:
        model_group_id = conn.execute(
            """
                insert into triage.model_groups
                    (model_group_hash, model_type, hyperparameters, feature_list)
                values (%(hash)s, 'DT', '{}', '{}') returning model_group_id
                """,
            {"hash": f"mg-{model_artifact_id[:8]}"},
        ).fetchone()["model_group_id"]
        return conn.execute(
            """
                insert into triage.models (model_group_id, model_hash)
                values (%(group_id)s, %(hash)s) returning model_id
                """,
            {"group_id": model_group_id, "hash": model_artifact_id},
        ).fetchone()["model_id"]


def add_prediction(pool, model_id):
    with pool.connection() as conn:
        conn.execute(
            """
                insert into triage.predictions
                    (model_id, entity_id, as_of_date, split_kind, score)
                values (%(model_id)s, 1, '2026-01-01', 'test', 0.5)
                """,
            {"model_id": model_id},
        )


def test_usage_by_active_experiment_keeps_artifact_live(triage_db):
    experiment = make_experiment(triage_db)
    run_id = make_run(triage_db, experiment)
    cohort = build(
        triage_db, derive("cohort", {"q": 1}, source_pins=PINS), "cohort", {"q": 1}
    )
    record_use(triage_db, run_id, [cohort.id])

    assert gc_candidates(triage_db) == []

    archive_experiment(triage_db, experiment)
    assert [row["artifact_id"] for row in gc_candidates(triage_db)] == [cohort.id]


def test_liveness_includes_the_upstream_closure(triage_db):
    experiment = make_experiment(triage_db)
    run_id = make_run(triage_db, experiment)
    cohort = build(
        triage_db, derive("cohort", {"q": 1}, source_pins=PINS), "cohort", {"q": 1}
    )
    matrix_derivation = derive("matrix", {"m": 1}, parents=[cohort], source_pins=PINS)
    build(triage_db, matrix_derivation, "matrix", {"m": 1}, parents=[cohort.id])
    # only the matrix is recorded as used; the cohort must stay live via closure
    record_use(triage_db, run_id, [matrix_derivation.id])

    assert gc_candidates(triage_db) == []

    archive_experiment(triage_db, experiment)
    dead = {row["artifact_id"] for row in gc_candidates(triage_db)}
    assert dead == {cohort.id, matrix_derivation.id}


def test_predictions_pin_models_beyond_experiment_lifecycle(triage_db):
    experiment = make_experiment(triage_db)
    run_id = make_run(triage_db, experiment)
    model = build(
        triage_db, derive("model", {"c": "DT"}, source_pins=PINS), "model", {"c": "DT"}
    )
    record_use(triage_db, run_id, [model.id])
    model_id = make_model_row(triage_db, model.id)
    add_prediction(triage_db, model_id)

    archive_experiment(triage_db, experiment)
    assert gc_candidates(triage_db) == []  # pinned by its predictions


def test_runs_without_experiment_are_conservatively_live(triage_db):
    run_id = make_run(triage_db, experiment_hash=None)
    cohort = build(
        triage_db, derive("cohort", {"q": 1}, source_pins=PINS), "cohort", {"q": 1}
    )
    record_use(triage_db, run_id, [cohort.id])
    assert gc_candidates(triage_db) == []


def test_min_age_guard_protects_recent_builds(triage_db):
    build(triage_db, derive("cohort", {"q": 1}, source_pins=PINS), "cohort", {"q": 1})
    assert gc_candidates(triage_db, min_age_days=1) == []
    assert len(gc_candidates(triage_db, min_age_days=0)) == 1


def test_collect_deletes_slices_keeps_provenance_and_rebuilds(triage_db):
    cohort = build(
        triage_db, derive("cohort", {"q": 1}, source_pins=PINS), "cohort", {"q": 1}
    )
    with triage_db.connection() as conn:
        conn.execute(
            "insert into triage.cohorts (cohort_hash, entity_id, as_of_date)"
            " values (%(hash)s, 1, '2026-01-01'), (%(hash)s, 2, '2026-01-01')",
            {"hash": cohort.id},
        )

    external = collect(triage_db, [cohort.id])
    assert external == []  # cohort outputs are in-PG, nothing for the storage layer

    with triage_db.connection() as conn:
        remaining = conn.execute(
            "select count(*) as n from triage.cohorts where cohort_hash = %(hash)s",
            {"hash": cohort.id},
        ).fetchone()["n"]
    assert remaining == 0

    artifact = get_artifact(triage_db, cohort.id)
    assert artifact is not None  # provenance survives collection
    assert artifact["status"] == "collected"
    assert cache_hit(triage_db, cohort) is None  # rebuilds on next demand


def test_collect_returns_file_backed_outputs_for_the_storage_layer(triage_db):
    matrix = derive("matrix", {"m": 1}, source_pins=PINS)
    begin_artifact(triage_db, matrix, "matrix", {"m": 1}, source_pins=PINS)
    mark_built(triage_db, matrix.id, output_ref="file:///tmp/m.parquet")

    external = collect(triage_db, [matrix.id])
    assert external == [
        {
            "artifact_id": matrix.id,
            "kind": "matrix",
            "output_ref": "file:///tmp/m.parquet",
        }
    ]


def test_collect_skips_virtual_feature_group_outputs(triage_db):
    # A feature_group consumed inline as Arrow (matrix.py) has no in-PG slice and
    # no file — its columns land in the matrix Parquet. Its sentinel output_ref must
    # not be routed for storage-layer deletion (no spurious "already absent" log);
    # it is only flipped to 'collected'.
    fg = derive("feature_group", {"f": 1}, source_pins=PINS)
    begin_artifact(triage_db, fg, "feature_group", {"f": 1}, source_pins=PINS)
    mark_built(triage_db, fg.id, output_ref=FEATURE_GROUP_OUTPUT_REF)

    external = collect(triage_db, [fg.id])
    assert external == []  # virtual: nothing for the storage layer to delete

    artifact = get_artifact(triage_db, fg.id)
    assert artifact is not None  # provenance survives collection
    assert artifact["status"] == "collected"


def test_delete_outputs_removes_files_through_the_storage_layer(triage_db, tmp_path):
    matrix_file = tmp_path / "m.parquet"
    matrix_file.write_bytes(b"parquet-bytes")
    model_file = tmp_path / "model.joblib"
    model_file.write_bytes(b"joblib-bytes")

    matrix = build(
        triage_db, derive("matrix", {"m": 1}, source_pins=PINS), "matrix", {"m": 1}
    )
    model = build(
        triage_db, derive("model", {"k": 1}, source_pins=PINS), "model", {"k": 1}
    )
    # mark_built records the on-disk path as the output_ref (bare path, the greenfield form)
    mark_built(triage_db, matrix.id, output_ref=str(matrix_file))
    mark_built(triage_db, model.id, output_ref=str(model_file))

    external = collect(triage_db, [matrix.id, model.id])
    result = delete_outputs(None, external)

    assert not matrix_file.exists()
    assert not model_file.exists()
    assert set(result["deleted"]) == {str(matrix_file), str(model_file)}
    assert result["absent"] == []


def test_delete_outputs_tolerates_already_absent_files(triage_db, tmp_path):
    gone = tmp_path / "gone.parquet"  # never created
    matrix = build(
        triage_db, derive("matrix", {"m": 2}, source_pins=PINS), "matrix", {"m": 2}
    )
    mark_built(triage_db, matrix.id, output_ref=str(gone))

    result = delete_outputs(None, collect(triage_db, [matrix.id]))

    assert result["deleted"] == []
    assert result["absent"] == [str(gone)]


def test_collect_refuses_non_built_artifacts(triage_db):
    failed = derive("matrix", {"m": 1}, source_pins=PINS)
    begin_artifact(triage_db, failed, "matrix", {"m": 1}, source_pins=PINS)
    with pytest.raises(ValueError, match="only 'built'"):
        collect(triage_db, [failed.id])
    with pytest.raises(ValueError, match="no such artifact"):
        collect(triage_db, ["deadbeef"])


def test_purge_deletes_dead_rows_and_cascades(triage_db):
    cohort = build(
        triage_db, derive("cohort", {"q": 1}, source_pins=PINS), "cohort", {"q": 1}
    )
    matrix_derivation = derive("matrix", {"m": 1}, parents=[cohort], source_pins=PINS)
    build(triage_db, matrix_derivation, "matrix", {"m": 1}, parents=[cohort.id])

    collect(triage_db, [cohort.id, matrix_derivation.id])
    purged = purge(triage_db)
    assert set(purged) == {cohort.id, matrix_derivation.id}
    assert get_artifact(triage_db, cohort.id) is None

    with triage_db.connection() as conn:
        edges = conn.execute(
            "select count(*) as n from triage.artifact_inputs"
        ).fetchone()["n"]
    assert edges == 0


def test_purge_retains_parents_with_surviving_children(triage_db):
    cohort = build(
        triage_db, derive("cohort", {"q": 1}, source_pins=PINS), "cohort", {"q": 1}
    )
    matrix_derivation = derive("matrix", {"m": 1}, parents=[cohort], source_pins=PINS)
    build(triage_db, matrix_derivation, "matrix", {"m": 1}, parents=[cohort.id])

    # only the parent is collected; the dead child is still 'built'
    collect(triage_db, [cohort.id])
    assert purge(triage_db) == []  # parent retained: child's edge still needs it
    assert get_artifact(triage_db, cohort.id) is not None

    collect(triage_db, [matrix_derivation.id])
    purged = purge(triage_db)
    assert set(purged) == {cohort.id, matrix_derivation.id}


def test_purge_spares_live_and_built_artifacts(triage_db):
    experiment = make_experiment(triage_db)
    run_id = make_run(triage_db, experiment)
    live = build(
        triage_db, derive("cohort", {"q": 1}, source_pins=PINS), "cohort", {"q": 1}
    )
    record_use(triage_db, run_id, [live.id])
    dead_but_built = build(
        triage_db, derive("cohort", {"q": 2}, source_pins=PINS), "cohort", {"q": 2}
    )

    assert purge(triage_db) == []  # nothing collected/failed and dead yet
    assert get_artifact(triage_db, live.id) is not None
    assert get_artifact(triage_db, dead_but_built.id) is not None


def test_predictions_fk_restricts_model_deletion(triage_db):
    model = build(
        triage_db, derive("model", {"c": "DT"}, source_pins=PINS), "model", {"c": "DT"}
    )
    model_id = make_model_row(triage_db, model.id)
    add_prediction(triage_db, model_id)

    with pytest.raises(IntegrityError):
        with triage_db.connection() as conn:
            conn.execute(
                "delete from triage.models where model_id = %(id)s",
                {"id": model_id},
            )


def test_archive_is_idempotent_and_fails_on_unknown(triage_db):
    experiment = make_experiment(triage_db)
    archive_experiment(triage_db, experiment)
    with triage_db.connection() as conn:
        first = conn.execute(
            "select archived_at from triage.experiments where experiment_hash = %(h)s",
            {"h": experiment},
        ).fetchone()["archived_at"]
    archive_experiment(triage_db, experiment)  # idempotent, keeps timestamp
    with triage_db.connection() as conn:
        second = conn.execute(
            "select archived_at from triage.experiments where experiment_hash = %(h)s",
            {"h": experiment},
        ).fetchone()["archived_at"]
    assert first == second

    with pytest.raises(ValueError, match="no such experiment"):
        archive_experiment(triage_db, "ghost")


# ------------------------------------------------------------------ feature slices (#105)


def _slice(pool, run_id, tag: str, tmp_path, kind="feature_group", subdir="features"):
    """A built per-date slice: no input edges, a real file under ``subdir``."""
    from triage.artifacts import begin_slice

    deriv = derive(kind, {"slice": tag}, source_pins=PINS)
    path = tmp_path / subdir / f"{tag}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"slice")
    assert begin_slice(
        pool,
        deriv,
        config={"slice": tag},
        source_pins=PINS,
        engine_versions={},
        run_id=run_id,
        kind=kind,
    )
    mark_built(pool, deriv.id, output_ref=str(path))
    return deriv


def _matrix_over(pool, run_id, tag, parents):
    deriv = derive("matrix", {"m": tag}, parents=parents, source_pins=PINS)
    begin_artifact(
        pool,
        deriv,
        "matrix",
        {"m": tag},
        source_pins=PINS,
        run_id=run_id,
        parents=[p.id for p in parents],
    )
    mark_built(pool, deriv.id, output_ref=f"/nonexistent/{tag}.parquet")
    return deriv


# Feature slices (#105) and history slices (#111) share one shape: file-backed, no edges.
SLICE_KINDS = pytest.mark.parametrize(
    ("kind", "subdir"),
    [("feature_group", "features"), ("target_history", "target_history")],
)


@SLICE_KINDS
def test_slices_of_a_live_matrix_stay_and_go_with_it(triage_db, tmp_path, kind, subdir):
    exp_a = make_experiment(triage_db, "exp-a")
    exp_b = make_experiment(triage_db, "exp-b")
    run_a, run_b = make_run(triage_db, exp_a), make_run(triage_db, exp_b)

    # grid A and grid B: different cohorts, one shared slice date
    cohort_a = build(
        triage_db, derive("cohort", {"grid": "a"}, source_pins=PINS), "cohort", {}
    )
    cohort_b = build(
        triage_db, derive("cohort", {"grid": "b"}, source_pins=PINS), "cohort", {}
    )
    only_a = _slice(triage_db, run_a, "2014-01-01", tmp_path, kind, subdir)
    shared = _slice(triage_db, run_a, "2014-02-01", tmp_path, kind, subdir)
    matrix_a = _matrix_over(triage_db, run_a, "a", [only_a, shared, cohort_a])
    matrix_b = _matrix_over(triage_db, run_b, "b", [shared, cohort_b])
    record_use(triage_db, run_a, [cohort_a.id, only_a.id, shared.id, matrix_a.id])
    record_use(triage_db, run_b, [cohort_b.id, shared.id, matrix_b.id])

    assert gc_candidates(triage_db) == []  # both experiments live

    archive_experiment(triage_db, exp_a)
    dead = {row["artifact_id"] for row in gc_candidates(triage_db)}
    # With no cohort edge, grid A's cohort is collectable while the shared slice stays
    # live through grid B's matrix.
    assert dead == {cohort_a.id, only_a.id, matrix_a.id}

    external = collect(triage_db, sorted(dead))
    slice_items = [item for item in external if item["kind"] == kind]
    only_a_file = str(tmp_path / subdir / "2014-01-01.parquet")
    assert [item["output_ref"] for item in slice_items] == [only_a_file]
    assert delete_outputs(None, slice_items)["deleted"] == [only_a_file]
    assert (tmp_path / subdir / "2014-02-01.parquet").exists()

    assert set(purge(triage_db)) == dead
    shared_row = get_artifact(triage_db, shared.id)
    assert shared_row is not None and shared_row["status"] == "built"
