"""Bind future provider calls to one concrete experiment execution.

Revision ID: 0004_experiment_execution
Revises: 0003_provider_calls
"""

from __future__ import annotations

from alembic import op

revision = "0004_experiment_execution"
down_revision = "0003_provider_calls"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SQLite can add a nullable column in place, preserving provider_call rowids
    # and the existing rubric_proposal foreign keys. Repository writes validate
    # execution_id against analysis_run before insert.
    op.execute("ALTER TABLE provider_call ADD COLUMN execution_id VARCHAR(36)")
    op.create_index(
        "ix_provider_call_experiment_execution",
        "provider_call",
        ["experiment_id", "execution_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_provider_call_experiment_execution", table_name="provider_call")
    # A non-destructive downgrade intentionally retains the nullable audit
    # column on SQLite; older code ignores it.
