"""a squared error too small for float8 counts as 0 instead of aborting the run (#123)

``power(d, 2)`` on ``double precision`` raises ``value out of range: underflow`` when ``d`` is
not zero and its square is below float8's range, i.e. for ``0 < |d| < ~1e-162``. One labeled
row scored at 1e-200 by an overconfident classifier therefore aborted the Brier score, and with
it the run. The model was already stored, so every retry failed at the same place. Multiplying
``d * d`` raises the same error.

``triage.square(d)`` returns 0 for ``|d| < 1e-150`` and ``power(d, 2)`` otherwise. The largest
value it drops is 1e-300, which cannot change a mean that any other row contributes to. The
functions that square an error now call it:

* ``probability_metric`` (0023) — ``brier``
* ``regression_metric`` (0035) — ``rmse`` and both sums of ``r2``
* ``common_rows_metrics`` (0031) — ``rmse_common``
* ``regression_residual_summary`` (0033) — ``rmse``

Downgrade restores those bodies and drops ``triage.square``.

Revision ID: 0044_squared_error_underflow
Revises: 0043_target_history_kind
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from alembic import op

revision = "0044_squared_error_underflow"
down_revision = "0043_target_history_kind"
branch_labels = None
depends_on = None


def _revision_module(module: str) -> ModuleType:
    """An earlier revision, loaded from its file (revision files are not importable by name)."""
    path = Path(__file__).with_name(f"{module}.py")
    spec = importlib.util.spec_from_file_location(f"_triage_rev_{module}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load migration {path}")
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def _between(text: str, start: str, end: str) -> str:
    """The slice of ``text`` from ``start`` up to ``end``, each found exactly once."""
    for anchor in (start, end):
        if text.count(anchor) != 1:
            raise RuntimeError(
                f"anchor {anchor[:60]!r} occurs {text.count(anchor)} times, expected once"
            )
    return text[text.index(start) : text.index(end)]


def _replace_once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise RuntimeError(
            f"anchor {old[:60]!r} occurs {text.count(old)} times, expected once"
        )
    return text.replace(old, new)


def _or_replace(ddl: str, start: str, end: str) -> str:
    """The ``create function`` statement between two anchors, as ``create or replace``."""
    return _between(ddl, start, end).replace("create ", "create or replace ", 1)


SQUARE_DDL = r"""
create function triage.square(d double precision)
returns double precision language sql immutable parallel safe as $$
  select case when abs(d) < 1e-150 then 0::double precision else power(d, 2) end;
$$;
comment on function triage.square(double precision) is
    'd squared, or 0 when |d| < 1e-150: power() raises on a float8 underflow.';
"""


# ------------------------------------------------------------------------- old bodies


def _probability_metric_0023() -> str:
    return _revision_module("0023_probability_metrics").PROBABILITY_METRIC_DDL


def _regression_metric_0035() -> str:
    return _revision_module("0035_allocation_metrics")._regression_metric_0035()


def _common_rows_metrics_0031() -> str:
    return _or_replace(
        _revision_module("0031_common_rows_and_coverage").COMMON_ROWS_DDL,
        "create function triage.common_rows_metrics(",
        "-- The common rows of the listed groups as a Subset;",
    )


def _residual_summary_0033() -> str:
    return _or_replace(
        _revision_module("0033_regression_residuals").UPGRADE_DDL,
        "create function triage.regression_residual_summary(",
        "-- Errors per segment of a cut, per date and pooled (as_of_date NULL).",
    )


# ------------------------------------------------------------------------- new bodies


def _probability_metric_0044() -> str:
    return _replace_once(
        _probability_metric_0023(),
        "power(score - (outcome > 0)::int, 2)",
        "triage.square(score - (outcome > 0)::int)",
    )


def _regression_metric_0044() -> str:
    body = _regression_metric_0035()
    for error in ("score - outcome", "outcome - score", "outcome - mean_y"):
        body = _replace_once(body, f"power({error}, 2)", f"triage.square({error})")
    return body


def _common_rows_metrics_0044() -> str:
    return _replace_once(
        _common_rows_metrics_0031(),
        "power(own.score - own.outcome, 2)",
        "triage.square(own.score - own.outcome)",
    )


def _residual_summary_0044() -> str:
    return _replace_once(
        _residual_summary_0033(), "power(r.abs_err, 2)", "triage.square(r.abs_err)"
    )


def upgrade() -> None:
    op.execute(SQUARE_DDL)
    op.execute(_probability_metric_0044())
    op.execute(_regression_metric_0044())
    op.execute(_common_rows_metrics_0044())
    op.execute(_residual_summary_0044())


def downgrade() -> None:
    op.execute(_residual_summary_0033())
    op.execute(_common_rows_metrics_0031())
    op.execute(_regression_metric_0035())
    op.execute(_probability_metric_0023())
    op.execute("drop function triage.square(double precision)")
