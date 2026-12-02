"""Feature slices: identity, hit/miss, partial reuse, empty dates, failure paths and races (#105).

Each test resolves slices directly through :func:`resolve_slices` over a small two-entity
schema. featurizer calls are counted by wrapping ``triage.adapters.matrix._run_featurizer``,
which the slice module calls once per resolve over the dates it owns. The storage-facing
tests run on the local file system and on a moto S3 bucket.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from typing import Any

import pyarrow as pa
import pytest

import triage.adapters.feature_slices as fs
import triage.adapters.matrix as matrix_mod
from triage.adapters.cohort import build_cohort
from triage.adapters.feature_slices import (
    featurizer_identity,
    resolve_slices,
    slice_derivation,
)
from triage.artifacts import begin_slice, get_artifact, mark_failed_if_owner
from triage.profiles.storage import LocalStorage, write_arrow

DATES = [date(2014, 1, 1), date(2014, 2, 1), date(2014, 3, 1), date(2014, 4, 1)]
EMPTY_DATE = date(2012, 1, 1)  # before every signup: the cohort has no rows on it
PINS: dict[str, str | None] = {"customers": "v1", "orders": "v1"}

COHORT_QUERY = (
    "select customer_id as entity_id from customers where signup_date < {as_of_date}"
)
REGION = "us-east-1"
BUCKET = "triage-slices-test"


def _featurizer_config(intervals: list[str] | None = None) -> dict[str, Any]:
    return {
        "target": "customers",
        "max_depth": 2,
        "intervals": intervals or ["P3650D"],
        "aggregations": ["count", "sum", "mean"],
        "transformations": ["identity"],
        "entities": [
            {
                "alias": "customers",
                "id": "customer_id",
                "table": "customers",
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
            }
        ],
    }


def _new_run(engine) -> str:
    with engine.connection() as conn:
        conn.execute(
            "insert into triage.experiments (experiment_hash, config, problem_type)"
            " values ('exp-slices', '{}'::jsonb, 'classification')"
            " on conflict do nothing"
        )
        run_id = conn.execute(
            "insert into triage.runs (experiment_hash, profile)"
            " values ('exp-slices', 'local') returning run_id"
        ).fetchone()["run_id"]
    return str(run_id)


def _seed(engine) -> None:
    with engine.connection() as conn:
        conn.execute(
            "create table customers"
            " (customer_id bigint primary key, signup_date date, age int)"
        )
        conn.execute(
            "insert into customers values"
            " (1, date '2013-01-01', 30), (2, date '2013-06-01', 40),"
            " (3, date '2014-02-15', 50)"
        )
        conn.execute(
            "create table orders (order_id bigint primary key, customer_id bigint,"
            " order_date date, amount double precision)"
        )
        conn.execute(
            "insert into orders values"
            " (10, 1, date '2013-12-01', 100.0), (11, 1, date '2014-02-10', 300.0),"
            " (20, 2, date '2014-03-05', 50.0), (30, 3, date '2014-03-20', 70.0)"
        )


def _cohort(engine, run_id, dates) -> tuple[str, dict[str, Any]]:
    config = {"query": COHORT_QUERY}
    cohort_id = build_cohort(
        engine,
        run_id,
        cohort_query_template=COHORT_QUERY,
        as_of_dates=dates,
        config=config,
        source_pins={"customers": "v1"},
    )
    row = get_artifact(engine, cohort_id)
    assert row is not None
    return cohort_id, dict(row["config"])


class _Calls:
    """Wraps ``_run_featurizer`` and records the dates of every call."""

    def __init__(self, monkeypatch) -> None:
        self.dates: list[list[date]] = []
        real = matrix_mod._run_featurizer

        def wrapped(db, cfg, as_of_dates, cohort_id, **kwargs):
            self.dates.append(sorted(as_of_dates))
            return real(db, cfg, as_of_dates, cohort_id, **kwargs)

        monkeypatch.setattr(matrix_mod, "_run_featurizer", wrapped)


@pytest.fixture(params=["local", "s3"])
def storage_env(request, tmp_path, monkeypatch) -> Iterator[tuple[Any, str]]:
    """``(storage, storage_root)`` on the local FS, or on a moto S3 bucket."""
    if request.param == "local":
        yield LocalStorage(), str(tmp_path / "artifacts")
        return
    import boto3
    from moto import mock_aws

    from triage.profiles.storage import S3Storage

    for key in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SECURITY_TOKEN",
        "AWS_SESSION_TOKEN",
    ):
        monkeypatch.setenv(key, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    with mock_aws():
        boto3.client("s3", region_name=REGION).create_bucket(Bucket=BUCKET)
        yield S3Storage(region=REGION), f"s3://{BUCKET}/project"


def _resolve(engine, run_id, cohort_id, cohort_config, dates, storage, root, **kw):
    cfg = kw.pop("featurizer_config", _featurizer_config())
    pins = kw.pop("pins", PINS)
    derivs = {d: slice_derivation(cfg, cohort_config, d, pins) for d in dates}
    return resolve_slices(
        engine,
        run_id,
        derivs,
        featurizer_config=cfg,
        cohort_config=cohort_config,
        cohort_artifact_id=cohort_id,
        source_pins=pins,
        storage=storage,
        storage_root=root,
        run_featurizer=lambda *a, **k: matrix_mod._run_featurizer(*a, **k),
        target_id_of=matrix_mod._target_id_column,
    )


def _statuses(engine, ids) -> dict[str, str]:
    with engine.connection() as conn:
        rows = conn.execute(
            "select artifact_id, status from triage.artifacts"
            " where artifact_id = any(%(ids)s)",
            {"ids": list(ids)},
        ).fetchall()
    return {r["artifact_id"]: r["status"] for r in rows}


# ------------------------------------------------------------------------- hit / miss


def test_cold_build_one_call_then_superset_computes_only_new_dates(
    db_pool_greenfield, storage_env, monkeypatch
):
    engine = db_pool_greenfield
    storage, root = storage_env
    _seed(engine)
    run_id = _new_run(engine)
    cohort_id, cohort_cfg = _cohort(engine, run_id, [*DATES, date(2014, 5, 1)])
    calls = _Calls(monkeypatch)

    cold = _resolve(engine, run_id, cohort_id, cohort_cfg, DATES[:3], storage, root)
    assert calls.dates == [DATES[:3]]
    assert (cold.n_hit, cold.n_built) == (0, 3)
    for slice_id in cold.ids:
        row = get_artifact(engine, slice_id)
        assert row is not None and row["status"] == "built"
        assert row["kind"] == "feature_group"
        assert storage.exists(row["output_ref"])
        assert "/features/" in row["output_ref"]
    # D1: no artifact_inputs edge from a slice to anything (the cohort above all).
    with engine.connection() as conn:
        n_edges = conn.execute(
            "select count(*) as n from triage.artifact_inputs"
            " where artifact_id = any(%(ids)s)",
            {"ids": list(cold.ids)},
        ).fetchone()["n"]
    assert n_edges == 0

    superset = [*DATES, date(2014, 5, 1)]
    warm = _resolve(engine, run_id, cohort_id, cohort_cfg, superset, storage, root)
    assert calls.dates[1:] == [[DATES[3], date(2014, 5, 1)]]
    assert (warm.n_hit, warm.n_built) == (3, 2)
    # rows: customer 1 and 2 on every date, 3 from March
    assert warm.table.num_rows == 2 + 2 + 3 + 3 + 3

    again = _resolve(engine, run_id, cohort_id, cohort_cfg, superset, storage, root)
    assert len(calls.dates) == 2  # no third call
    assert again.n_hit == 5
    assert again.table.equals(warm.table)


def test_deleted_file_is_rebuilt_and_partial_hit_matches_all_fresh(
    db_pool_greenfield, storage_env, monkeypatch
):
    engine = db_pool_greenfield
    storage, root = storage_env
    _seed(engine)
    run_id = _new_run(engine)
    cohort_id, cohort_cfg = _cohort(engine, run_id, DATES)
    calls = _Calls(monkeypatch)

    fresh = _resolve(engine, run_id, cohort_id, cohort_cfg, DATES, storage, root)
    for slice_id in fresh.ids[1:]:  # keep 1 of 4, delete 3 behind their built rows
        row = get_artifact(engine, slice_id)
        assert row is not None
        assert storage.delete(row["output_ref"])

    partial = _resolve(engine, run_id, cohort_id, cohort_cfg, DATES, storage, root)
    assert calls.dates[1] == DATES[1:]
    assert (partial.n_hit, partial.n_built) == (1, 3)
    assert partial.table.schema.equals(fresh.table.schema)
    assert partial.table.equals(fresh.table)
    assert all(s == "built" for s in _statuses(engine, partial.ids).values())


def test_empty_date_round_trips_with_full_schema(
    db_pool_greenfield, tmp_path, monkeypatch
):
    engine = db_pool_greenfield
    _seed(engine)
    run_id = _new_run(engine)
    dates = [EMPTY_DATE, DATES[0]]
    cohort_id, cohort_cfg = _cohort(engine, run_id, dates)
    storage, root = LocalStorage(), str(tmp_path / "a")
    calls = _Calls(monkeypatch)

    first = _resolve(engine, run_id, cohort_id, cohort_cfg, dates, storage, root)
    empty = get_artifact(engine, first.ids[0])
    assert empty is not None and empty["status"] == "built"
    from triage.profiles.storage import read_arrow

    back = read_arrow(storage, empty["output_ref"])
    assert back.num_rows == 0
    assert back.schema.equals(first.table.schema)

    second = _resolve(engine, run_id, cohort_id, cohort_cfg, dates, storage, root)
    assert len(calls.dates) == 1
    assert second.n_hit == 2


def test_schema_mismatch_raises_naming_the_column(db_pool_greenfield, tmp_path):
    engine = db_pool_greenfield
    _seed(engine)
    run_id = _new_run(engine)
    cohort_id, cohort_cfg = _cohort(engine, run_id, DATES[:2])
    storage, root = LocalStorage(), str(tmp_path / "a")
    first = _resolve(engine, run_id, cohort_id, cohort_cfg, DATES[:2], storage, root)

    row = get_artifact(engine, first.ids[1])
    assert row is not None
    table = first.table.slice(0, 1)
    changed = table.set_column(
        table.schema.get_field_index("age"),
        "age",
        pa.array([str(v) for v in table.column("age").to_pylist()]),
    )
    write_arrow(storage, row["output_ref"], changed)

    with pytest.raises(ValueError, match=r"column 'age'"):
        _resolve(engine, run_id, cohort_id, cohort_cfg, DATES[:2], storage, root)


def test_sharded_config_merges_before_splitting(
    db_pool_greenfield, tmp_path, monkeypatch
):
    """A config featurizer shards into column groups yields one table per slice."""
    engine = db_pool_greenfield
    _seed(engine)
    run_id = _new_run(engine)
    cohort_id, cohort_cfg = _cohort(engine, run_id, DATES[:2])
    storage, root = LocalStorage(), str(tmp_path / "a")

    import featurizer.featurizer as fz

    real = fz.Featurizer.to_arrow

    def sharded(self, **kwargs):
        table = real(self, **kwargs)
        keys = ["as_of_date", "customer_id"]
        rest = [c for c in table.column_names if c not in keys]
        half = len(rest) // 2
        from collections import OrderedDict

        return OrderedDict(
            group_000=table.select(keys + rest[:half]),
            group_001=table.select(keys + rest[half:]),
        )

    whole = _resolve(engine, run_id, cohort_id, cohort_cfg, DATES[:2], storage, root)
    monkeypatch.setattr(fz.Featurizer, "to_arrow", sharded)
    other = _featurizer_config(intervals=["P3651D"])  # a new id, so it is computed
    split = _resolve(
        engine,
        run_id,
        cohort_id,
        cohort_cfg,
        DATES[:2],
        storage,
        root,
        featurizer_config=other,
    )
    assert split.table.num_rows == whole.table.num_rows
    assert len(split.table.column_names) == len(whole.table.column_names)
    assert split.table.column_names[:2] == ["as_of_date", "customer_id"]


# ---------------------------------------------------------------------------- identity


def test_slice_identity_is_grid_independent_and_tracks_its_inputs(monkeypatch):
    cfg = _featurizer_config()
    cohort = {"query": COHORT_QUERY, "as_of_dates": ["2014-01-01"]}
    base = slice_derivation(cfg, cohort, DATES[0], PINS).id

    # the temporal grid (the cohort's date union) and feature_groups do not enter
    regridded = {**cohort, "as_of_dates": ["2014-01-01", "2015-01-01"]}
    assert slice_derivation(cfg, regridded, DATES[0], PINS).id == base
    grouped = {**cfg, "feature_groups": {"definitions": ["*"]}}
    assert slice_derivation(grouped, cohort, DATES[0], PINS).id == base
    assert featurizer_identity(grouped) == featurizer_identity(cfg)

    # featurizer config, cohort query, date, pins and the featurizer version do
    assert (
        slice_derivation(_featurizer_config(["P30D"]), cohort, DATES[0], PINS).id
        != base
    )
    other_query = {**cohort, "query": COHORT_QUERY + " and age > 0"}
    assert slice_derivation(cfg, other_query, DATES[0], PINS).id != base
    assert slice_derivation(cfg, cohort, DATES[1], PINS).id != base
    assert slice_derivation(cfg, cohort, DATES[0], {**PINS, "orders": "v2"}).id != base
    real = fs.engine_versions_for
    monkeypatch.setattr(
        fs,
        "engine_versions_for",
        lambda kind: {**real(kind), "featurizer": "99.0.0"},
    )
    assert slice_derivation(cfg, cohort, DATES[0], PINS).id != base


def test_grid_change_reuses_the_shared_date(db_pool_greenfield, tmp_path, monkeypatch):
    engine = db_pool_greenfield
    _seed(engine)
    run_id = _new_run(engine)
    storage, root = LocalStorage(), str(tmp_path / "a")
    grid_a = [DATES[0], DATES[2]]
    grid_b = [DATES[1], DATES[2]]
    cohort_a, cfg_a = _cohort(engine, run_id, grid_a)
    cohort_b, cfg_b = _cohort(engine, run_id, grid_b)
    assert cohort_a != cohort_b
    with engine.connection() as conn:
        rows = [
            conn.execute(
                "select array_agg(entity_id order by entity_id) as ids"
                " from triage.cohorts where cohort_hash = %(h)s and as_of_date = %(d)s",
                {"h": h, "d": DATES[2]},
            ).fetchone()["ids"]
            for h in (cohort_a, cohort_b)
        ]
    assert rows[0] == rows[1]

    calls = _Calls(monkeypatch)
    a = _resolve(engine, run_id, cohort_a, cfg_a, grid_a, storage, root)
    b = _resolve(engine, run_id, cohort_b, cfg_b, grid_b, storage, root)
    assert a.ids[1] == b.ids[1]
    assert calls.dates == [grid_a, [DATES[1]]]
    assert b.n_hit == 1


# ----------------------------------------------------------------------- failure paths


def test_featurizer_error_surfaces_and_marks_owned_slices_failed(
    db_pool_greenfield, tmp_path, monkeypatch
):
    engine = db_pool_greenfield
    _seed(engine)
    run_id = _new_run(engine)
    cohort_id, cohort_cfg = _cohort(engine, run_id, DATES)
    storage, root = LocalStorage(), str(tmp_path / "a")

    class Boom(RuntimeError):
        pass

    def broken(*args, **kwargs):
        raise Boom("featurizer exploded")

    monkeypatch.setattr(matrix_mod, "_run_featurizer", broken)
    with pytest.raises(Boom, match="featurizer exploded"):
        _resolve(engine, run_id, cohort_id, cohort_cfg, DATES, storage, root)
    ids = [
        slice_derivation(_featurizer_config(), cohort_cfg, d, PINS).id for d in DATES
    ]
    assert set(_statuses(engine, ids).values()) == {"failed"}


def test_write_error_at_slice_k_keeps_earlier_slices_built(
    db_pool_greenfield, storage_env, monkeypatch
):
    engine = db_pool_greenfield
    storage, root = storage_env
    _seed(engine)
    run_id = _new_run(engine)
    cohort_id, cohort_cfg = _cohort(engine, run_id, DATES)
    real = fs.write_arrow
    written: list[str] = []

    def flaky(storage_, uri, table):
        if len(written) == 2:
            raise OSError("disk full")
        written.append(uri)
        real(storage_, uri, table)

    monkeypatch.setattr(fs, "write_arrow", flaky)
    with pytest.raises(OSError, match="disk full"):
        _resolve(engine, run_id, cohort_id, cohort_cfg, DATES, storage, root)
    ids = [
        slice_derivation(_featurizer_config(), cohort_cfg, d, PINS).id for d in DATES
    ]
    statuses = _statuses(engine, ids)
    assert [statuses[i] for i in ids] == ["built", "built", "failed", "failed"]
    for slice_id in ids[:2]:
        row = get_artifact(engine, slice_id)
        assert row is not None and storage.exists(row["output_ref"])


def test_two_run_race(db_pool_greenfield, storage_env, monkeypatch):
    engine = db_pool_greenfield
    storage, root = storage_env
    _seed(engine)
    run_a, run_b = _new_run(engine), _new_run(engine)
    cohort_id, cohort_cfg = _cohort(engine, run_a, DATES[:1])
    cfg = _featurizer_config()
    deriv = slice_derivation(cfg, cohort_cfg, DATES[0], PINS)
    config = fs.slice_config(cfg, cohort_cfg, DATES[0])

    def claim(run_id: str, reclaim: bool = False) -> bool:
        return begin_slice(
            engine,
            deriv,
            config=config,
            source_pins=PINS,
            engine_versions={},
            run_id=run_id,
            reclaim_built=reclaim,
        )

    _resolve(engine, run_a, cohort_id, cohort_cfg, DATES[:1], storage, root)
    # run B cannot demote A's built slice, and B's failure path leaves it alone
    assert claim(run_b) is False
    assert mark_failed_if_owner(engine, deriv.id, run_b) is False
    assert _statuses(engine, [deriv.id]) == {deriv.id: "built"}

    # a row B took over (A's file went missing) and A then tries to fail stays B's
    assert claim(run_b, reclaim=True) is True
    assert mark_failed_if_owner(engine, deriv.id, run_a) is False
    row = get_artifact(engine, deriv.id)
    assert row is not None
    assert (row["status"], str(row["built_by_run"])) == ("building", run_b)


def test_unpinned_source_reuses_within_the_run_only(
    db_pool_greenfield, tmp_path, monkeypatch
):
    engine = db_pool_greenfield
    _seed(engine)
    run_1, run_2 = _new_run(engine), _new_run(engine)
    cohort_id, cohort_cfg = _cohort(engine, run_1, DATES[:2])
    storage, root = LocalStorage(), str(tmp_path / "a")
    pins = {"customers": "v1", "orders": None}
    calls = _Calls(monkeypatch)

    for run_id in (run_1, run_1, run_2):
        _resolve(
            engine, run_id, cohort_id, cohort_cfg, DATES[:2], storage, root, pins=pins
        )
    assert calls.dates == [DATES[:2], DATES[:2]]  # once in run 1, again in run 2


def test_begin_slice_claims_a_row_of_the_given_kind(db_pool_greenfield):
    """The slice core serves a second kind: history slices claim ``target_history`` rows."""
    engine = db_pool_greenfield
    run_id = _new_run(engine)
    with engine.connection() as conn:
        kinds = conn.execute(
            "select unnest(enum_range(null::triage.artifact_kind))::text as k"
        ).fetchall()
    assert "target_history" in [r["k"] for r in kinds]

    deriv = slice_derivation(_featurizer_config(), {"query": "x"}, DATES[0], PINS)
    assert begin_slice(
        engine,
        deriv,
        config={"as_of_date": DATES[0].isoformat()},
        source_pins=PINS,
        engine_versions={},
        run_id=run_id,
        kind="target_history",
    )
    row = get_artifact(engine, deriv.id)
    assert row is not None
    assert (row["kind"], row["status"]) == ("target_history", "building")
