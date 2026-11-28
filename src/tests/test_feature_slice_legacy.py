"""A project database that holds matrices from before and after feature slices (#105).

Before, a matrix's feature parent was one virtual ``feature_group`` row (sentinel
``output_ref``, a cohort edge, no file). After, it is one stored slice per date. Lineage, the
derivation-graph endpoint, GC collect, purge and a scoped reset must handle both in one
database.
"""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from tests.adapter_tests.test_feature_slice_reuse import GRID, _build, _setup
from triage.adapters.lineage import matrix_result_from_uuid, parents_of
from triage.artifacts import (
    FEATURE_GROUP_OUTPUT_REF,
    archive_experiment,
    begin_artifact,
    collect,
    gc_candidates,
    get_artifact,
    mark_built,
    purge,
    record_use,
)
from triage.dashboard.routes import run_derivation
from triage.derivation import as_uuid, derive
from triage.reset import ResetScope, delete_external, reset_results

PINS = {"customers": "v1"}


def _legacy_matrix(engine, run_id: str, cohort: str, tmp_path: Path) -> tuple[str, str]:
    """A pre-upgrade matrix: a virtual feature_group parent with a cohort edge."""
    fg = derive("feature_group", {"legacy": True}, source_pins=PINS)
    begin_artifact(
        engine,
        fg,
        "feature_group",
        {"legacy": True},
        source_pins=PINS,
        run_id=run_id,
        parents=[cohort],
    )
    mark_built(engine, fg.id, output_ref=FEATURE_GROUP_OUTPUT_REF)
    matrix = derive("matrix", {"legacy": True}, source_pins=PINS)
    path = tmp_path / "legacy.parquet"
    path.write_bytes(b"m")
    begin_artifact(
        engine,
        matrix,
        "matrix",
        {"legacy": True, "feature_group": {}},
        source_pins=PINS,
        run_id=run_id,
        parents=[fg.id, cohort],
    )
    mark_built(engine, matrix.id, output_ref=str(path))
    with engine.connection() as conn:
        conn.execute(
            "insert into triage.matrices"
            " (matrix_uuid, artifact_id, matrix_kind, storage_uri, built_by_run)"
            " values (%(u)s, %(a)s, 'train', %(s)s, %(r)s)",
            {"u": as_uuid(matrix.id), "a": matrix.id, "s": str(path), "r": run_id},
        )
    record_use(engine, run_id, [cohort, fg.id, matrix.id])
    return fg.id, matrix.id


def test_old_and_new_matrices_share_one_database(db_pool_greenfield, tmp_path):
    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)
    legacy_fg, legacy_matrix = _legacy_matrix(engine, run_id, cohort, tmp_path)
    new = _build(engine, run_id, cohort, labels, GRID[:2], tmp_path / "store")

    # lineage reads both matrices' parents and rebuilds both from triage.matrices
    assert parents_of(engine, legacy_matrix) == {
        "feature_group": legacy_fg,
        "cohort": cohort,
    }
    new_parents = parents_of(engine, new.matrix_artifact_id)
    assert (new_parents["cohort"], new_parents["labels"]) == (cohort, labels)
    assert new_parents["feature_group"] in new.feature_slice_artifact_ids
    for matrix_id in (legacy_matrix, new.matrix_artifact_id):
        rebuilt = matrix_result_from_uuid(engine, as_uuid(matrix_id))
        assert rebuilt.matrix_artifact_id == matrix_id

    # the derivation graph: one legacy feature node with a cohort edge, two slice roots
    graph = run_derivation(UUID(run_id), engine)
    kinds = [n["kind"] for n in graph["nodes"]]
    assert kinds.count("feature_group") == 3
    edges = {(e["parent_id"], e["artifact_id"]) for e in graph["edges"]}
    assert (cohort, legacy_fg) in edges
    assert not any(child in new.feature_slice_artifact_ids for _, child in edges)

    # GC: the legacy sentinel is only flipped; slice files go to the storage layer
    with engine.connection() as conn:
        experiment = conn.execute(
            "select experiment_hash from triage.runs where run_id = %(r)s",
            {"r": run_id},
        ).fetchone()["experiment_hash"]
    archive_experiment(engine, experiment)
    dead = [row["artifact_id"] for row in gc_candidates(engine)]
    assert legacy_fg in dead and set(new.feature_slice_artifact_ids) <= set(dead)
    with engine.connection() as conn:
        conn.execute(
            "delete from triage.matrices where artifact_id = any(%(a)s)", {"a": dead}
        )
    external = collect(engine, dead)
    refs = {item["output_ref"] for item in external}
    assert FEATURE_GROUP_OUTPUT_REF not in refs
    for slice_id in new.feature_slice_artifact_ids:
        row = get_artifact(engine, slice_id)
        assert row is not None and row["output_ref"] in refs
    purge(engine)
    assert get_artifact(engine, legacy_fg) is None


def test_scoped_reset_over_old_and_new_matrices(db_pool_greenfield, tmp_path):
    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)
    _legacy_matrix(engine, run_id, cohort, tmp_path)
    new = _build(engine, run_id, cohort, labels, GRID[:2], tmp_path / "store")
    with engine.connection() as conn:
        experiment = conn.execute(
            "select experiment_hash from triage.runs where run_id = %(r)s",
            {"r": run_id},
        ).fetchone()["experiment_hash"]

    result = reset_results(engine, ResetScope(experiments=(experiment,)), dry_run=False)
    assert FEATURE_GROUP_OUTPUT_REF not in result.external
    slice_refs = [r for r in result.external if "/features/" in r]
    assert len(slice_refs) == len(new.feature_slice_artifact_ids)
    delete_external(result)
    assert not result.failed
    assert all(not Path(r).exists() for r in slice_refs)
