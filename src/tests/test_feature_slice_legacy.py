"""A project database that holds matrices from before and after feature slices (#105).

Before, a matrix's feature parent was one virtual ``feature_group`` row (sentinel
``output_ref``, a cohort edge, no file). After, it is one stored slice per date. Lineage, the
derivation-graph endpoint, GC collect, purge and a scoped reset must handle both in one
database. The same holds for history matrices before and after history slices (#111).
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


def test_model_lineage_over_old_and_new_matrices(db_pool_greenfield, tmp_path):
    """``reconstruct_model_lineage`` (behind ``triage lineage``, ``score`` and ``retrain``)
    resolves a model whose train matrix has slice parents, and the same model once its matrix
    is rewired to a pre-upgrade sentinel feature_group with a cohort edge."""
    from tests.adapter_tests.test_run_orchestration import (
        _experiment_config,
        _seed_source,
    )
    from triage.adapters.lineage import reconstruct_model_lineage
    from triage.adapters.run import run_experiment
    from triage.profiles.storage import LocalStorage

    engine = db_pool_greenfield
    _seed_source(engine)
    result = run_experiment(
        engine,
        _experiment_config(),
        storage=LocalStorage(),
        storage_root=str(tmp_path / "store"),
        random_seed=42,
    )
    model_id = result.runs[0].splits[0].model_ids[0]
    new = reconstruct_model_lineage(engine, model_id)
    matrix_id = new.train_matrix_artifact_id
    with engine.connection() as conn:
        slice_parents = conn.execute(
            "select i.parent_id from triage.artifact_inputs i"
            " join triage.artifacts a on a.artifact_id = i.parent_id"
            " where i.artifact_id = %(m)s and a.kind = 'feature_group'",
            {"m": matrix_id},
        ).fetchall()
    assert slice_parents, "a new matrix has one feature_group parent per date"

    # Rewire the matrix as a pre-upgrade build: one sentinel feature_group with a cohort edge.
    run_id = str(result.runs[0].run_id)
    legacy_fg = derive("feature_group", {"legacy": True}, source_pins=PINS)
    begin_artifact(
        engine,
        legacy_fg,
        "feature_group",
        {"legacy": True},
        source_pins=PINS,
        run_id=run_id,
        parents=[parents_of(engine, matrix_id)["cohort"]],
    )
    mark_built(engine, legacy_fg.id, output_ref=FEATURE_GROUP_OUTPUT_REF)
    with engine.connection() as conn:
        conn.execute(
            "delete from triage.artifact_inputs i using triage.artifacts a"
            " where a.artifact_id = i.parent_id and i.artifact_id = %(m)s"
            " and a.kind = 'feature_group'",
            {"m": matrix_id},
        )
        conn.execute(
            "insert into triage.artifact_inputs (artifact_id, parent_id)"
            " values (%(m)s, %(p)s)",
            {"m": matrix_id, "p": legacy_fg.id},
        )
    old = reconstruct_model_lineage(engine, model_id)

    assert old.featurizer_config == new.featurizer_config
    assert old.cohort_config == new.cohort_config
    assert old.label_config == new.label_config
    assert old.fit_feature_list == new.fit_feature_list


def _pre_111_history_matrix(engine, run_id, cohort, labels, new, tmp_path) -> str:
    """A history matrix built before #111: its feature slices, no history parents."""
    matrix = derive("matrix", {"pre-111": True}, source_pins=PINS)
    path = tmp_path / "pre111.parquet"
    path.write_bytes(b"m")
    begin_artifact(
        engine,
        matrix,
        "matrix",
        {"pre-111": True, "feature_group": {}, "history_layout": "calendar"},
        source_pins=PINS,
        run_id=run_id,
        parents=[*new.feature_slice_artifact_ids, cohort, labels],
    )
    mark_built(engine, matrix.id, output_ref=str(path))
    with engine.connection() as conn:
        conn.execute(
            "insert into triage.matrices"
            " (matrix_uuid, artifact_id, matrix_kind, storage_uri, built_by_run)"
            " values (%(u)s, %(a)s, 'train', %(s)s, %(r)s)",
            {"u": as_uuid(matrix.id), "a": matrix.id, "s": str(path), "r": run_id},
        )
    record_use(engine, run_id, [matrix.id])
    return matrix.id


def test_history_matrices_before_and_after_history_slices(db_pool_greenfield, tmp_path):
    """#111: a history matrix without history parents and one with them share a database.

    Lineage, the derivation graph, GC collect, purge and a scoped reset handle both.
    """
    from tests.adapter_tests.test_history_slices import HISTORY

    engine = db_pool_greenfield
    run_id, cohort, labels = _setup(engine)
    new = _build(
        engine,
        run_id,
        cohort,
        labels,
        GRID[:2],
        tmp_path / "store",
        target_history=HISTORY,
    )
    assert len(new.history_slice_artifact_ids) == 2
    old = _pre_111_history_matrix(engine, run_id, cohort, labels, new, tmp_path)

    for matrix_id in (old, new.matrix_artifact_id):
        parents = parents_of(engine, matrix_id)
        assert (parents["cohort"], parents["labels"]) == (cohort, labels)
        assert matrix_result_from_uuid(
            engine, as_uuid(matrix_id)
        ).matrix_artifact_id == (matrix_id)
    assert "target_history" not in parents_of(engine, old)
    assert parents_of(engine, new.matrix_artifact_id)["target_history"] in (
        new.history_slice_artifact_ids
    )

    # the derivation graph: one target_history root per date, feeding the new matrix only
    graph = run_derivation(UUID(run_id), engine)
    history_nodes = [n for n in graph["nodes"] if n["kind"] == "target_history"]
    assert len(history_nodes) == 2
    edges = {(e["parent_id"], e["artifact_id"]) for e in graph["edges"]}
    for history_id in new.history_slice_artifact_ids:
        assert (history_id, new.matrix_artifact_id) in edges
        assert (history_id, old) not in edges
        assert not any(child == history_id for _, child in edges)

    # a scoped reset deletes the history files with the rest of the Experiment
    with engine.connection() as conn:
        experiment = conn.execute(
            "select experiment_hash from triage.runs where run_id = %(r)s",
            {"r": run_id},
        ).fetchone()["experiment_hash"]
    result = reset_results(engine, ResetScope(experiments=(experiment,)), dry_run=True)
    history_refs = [r for r in result.external if "/target_history/" in r]
    assert len(history_refs) == 2

    # GC: once the Experiment is archived, history slice files go to the storage layer
    archive_experiment(engine, experiment)
    dead = [row["artifact_id"] for row in gc_candidates(engine)]
    assert set(new.history_slice_artifact_ids) <= set(dead)
    assert old in dead
    with engine.connection() as conn:
        conn.execute(
            "delete from triage.matrices where artifact_id = any(%(a)s)", {"a": dead}
        )
    external = collect(engine, dead)
    refs = {item["output_ref"] for item in external if item["kind"] == "target_history"}
    assert refs == set(history_refs)
    purge(engine)
    for history_id in new.history_slice_artifact_ids:
        assert get_artifact(engine, history_id) is None
