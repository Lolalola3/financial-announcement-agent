"""Add many-to-many model generation audit links.

Revision ID: 0002_generation_links
Revises: 0001_initial
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_generation_links"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "generation_extraction_link",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("generation_id", sa.String(length=36), nullable=False),
        sa.Column("extraction_id", sa.String(length=36), nullable=False),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["extraction_id"], ["extraction.id"]),
        sa.ForeignKeyConstraint(["generation_id"], ["chunk_generation.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("generation_id", "extraction_id"),
    )
    op.execute(
        """
        INSERT INTO generation_extraction_link (id, generation_id, extraction_id, linked_at)
        SELECT lower(hex(randomblob(4))) || '-' || lower(hex(randomblob(2))) || '-4' ||
               substr(lower(hex(randomblob(2))), 2) || '-a' ||
               substr(lower(hex(randomblob(2))), 2) || '-' || lower(hex(randomblob(6))),
               id, extraction_id, created_at
        FROM chunk_generation
        WHERE extraction_id IS NOT NULL
        """
    )


def downgrade() -> None:
    op.drop_table("generation_extraction_link")
