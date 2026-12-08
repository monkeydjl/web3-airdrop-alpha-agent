"""Add action_queue_recommendations table for read-only recommendation reconciliation.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-08

Adds a lightweight append-only log table for emitted Today's Actions
recommendations so real same-batch reconciliation has a verifiable denominator
without altering scoring, curation, or backfill paths.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0017"
down_revision: str | Sequence[str] | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create action_queue_recommendations table and indexes."""
    from sqlalchemy import text

    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"
    id_type = "SERIAL PRIMARY KEY" if is_pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
    real_type = "DOUBLE PRECISION" if is_pg else "REAL"
    ts_type = "TIMESTAMPTZ" if is_pg else "TIMESTAMP"

    statements = [
        f"""
        CREATE TABLE IF NOT EXISTS action_queue_recommendations (
            id                {id_type},
            batch_id          TEXT NOT NULL,
            user_id           TEXT NOT NULL,
            project_id        TEXT NOT NULL,
            project_name      TEXT,
            task_id           TEXT NOT NULL,
            task_title        TEXT,
            category          TEXT,
            label             TEXT,
            stage             TEXT,
            project_score     {real_type},
            rank_score        {real_type},
            entry_url         TEXT,
            project_source    TEXT,
            evidence_snapshot TEXT,
            recommended_at    {ts_type} NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_aq_rec_time ON action_queue_recommendations(recommended_at)",
        (
            "CREATE INDEX IF NOT EXISTS idx_aq_rec_user_project_task "
            "ON action_queue_recommendations(user_id, project_id, task_id, recommended_at)"
        ),
        "CREATE INDEX IF NOT EXISTS idx_aq_rec_batch ON action_queue_recommendations(batch_id)",
    ]
    for stmt in statements:
        bind.execute(text(stmt))


def downgrade() -> None:
    """Drop action_queue_recommendations table and indexes."""
    from sqlalchemy import text

    bind = op.get_bind()
    bind.execute(text("DROP INDEX IF EXISTS idx_aq_rec_batch"))
    bind.execute(text("DROP INDEX IF EXISTS idx_aq_rec_user_project_task"))
    bind.execute(text("DROP INDEX IF EXISTS idx_aq_rec_time"))
    bind.execute(text("DROP TABLE IF EXISTS action_queue_recommendations"))
