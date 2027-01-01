"""a Run can be an import of scores (#84)

``triage import-predictions`` registers the scores of a model triage-pg did not train
against an Experiment's Cohort, labels and splits. The import is one attempt at the
Experiment's problem, so it is a Run of it, and ``triage.runs.purpose`` says which kind:
``'import'`` joins ``'experiment'``, ``'retrain'`` and ``'forward_score'`` (0003, ADR-0018).

No reader filters on ``purpose``. The Run rail, the monitoring views and the TUI print it.

Downgrade restores the three-value check. It refuses while an import Run exists, because
relabeling it as an ``'experiment'`` would hide that its models were never trained here.

Revision ID: 0045_run_purpose_import
Revises: 0044_squared_error_underflow
"""

from __future__ import annotations

from alembic import op

revision = "0045_run_purpose_import"
down_revision = "0044_squared_error_underflow"
branch_labels = None
depends_on = None


def _purpose_check(values: tuple[str, ...]) -> str:
    listed = ", ".join(f"'{v}'" for v in values)
    return (
        "alter table triage.runs"
        " drop constraint runs_purpose_check,"
        f" add constraint runs_purpose_check check (purpose in ({listed}))"
    )


_PURPOSES_0003 = ("experiment", "retrain", "forward_score")

DOWNGRADE_GUARD = r"""
do $$
declare
    n bigint;
begin
    select count(*) into n from triage.runs where purpose = 'import';
    if n > 0 then
        raise exception
            '% import Run(s) exist: this revision cannot be downgraded while they do',
            n
            using hint = 'Their models hold scores triage-pg did not compute. Delete the '
                         'Runs (and their models) first, or keep the revision.';
    end if;
end;
$$;
"""


def upgrade() -> None:
    op.execute(_purpose_check((*_PURPOSES_0003, "import")))


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD)
    op.execute(_purpose_check(_PURPOSES_0003))
