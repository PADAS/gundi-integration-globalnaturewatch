"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
"""
from app.actions.patches_store.migrate import run_sql

revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}
branch_labels = ${repr(branch_labels)}
depends_on = ${repr(depends_on)}


def upgrade() -> None:
    # Schema-qualify every name (gnw_patches.<table>): the search_path is
    # not set for you. A statement that waits more than a few seconds for a
    # lock fails the run, so it can be retried; keep each one quick to lock.
    run_sql(
        """
        """
    )


def downgrade() -> None:
    raise NotImplementedError("Patch store migrations are forward-only.")
