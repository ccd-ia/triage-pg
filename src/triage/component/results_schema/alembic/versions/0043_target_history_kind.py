"""a stored target-history series is an artifact of its own kind, ``target_history`` (#111)

The calendar target-history step ran the user's ``history_query`` for every as_of_date of
every matrix, so a date shared by seven train windows was queried seven times. The series of
one date is now stored once as a Parquet file and registered as an artifact of the new kind
``target_history``, which every matrix holding that date lists as a parent.

Upgrade adds the enum value outside the migration's transaction: PostgreSQL 11 refuses
``alter type ... add value`` inside a transaction block, and PostgreSQL 12+ refuses to use a
value in the transaction that added it. ``if not exists`` makes a retry idempotent.

Downgrade deletes the rows of that kind and their edges, and keeps the enum value.
PostgreSQL cannot drop an enum value, and rebuilding the type would mean dropping and
recreating ``triage.run_progress`` and every view over ``artifacts.kind``. An unused value
is harmless. A matrix that listed a ``target_history`` parent loses that edge and keeps its
row: the older code never reads history parents, so nothing it does breaks.

Revision ID: 0043_target_history_kind
Revises: 0042_ranks_label_probe
"""

from __future__ import annotations

from alembic import op

revision = "0043_target_history_kind"
down_revision = "0042_ranks_label_probe"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "alter type triage.artifact_kind add value if not exists 'target_history'"
        )


def downgrade() -> None:
    # Edges first: artifact_inputs.parent_id is ON DELETE RESTRICT. run_artifacts and the
    # other tables that reference artifacts cascade.
    op.execute(
        """
        delete from triage.artifact_inputs
        where artifact_id in (
                select artifact_id from triage.artifacts where kind = 'target_history')
           or parent_id in (
                select artifact_id from triage.artifacts where kind = 'target_history')
        """
    )
    op.execute("delete from triage.artifacts where kind = 'target_history'")
