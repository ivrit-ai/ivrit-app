"""a user's own RunPod key, refused on its last job: warned of before the next upload

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-14

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0011"
down_revision: Union[str, None] = "0010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # One row an account at most: the key a job last failed on for a reason the key is
    # to blame for (reason, an i18n key such as errorRunpodKeyRefused). key_hash is the
    # key's SHA-256, never the key, so the row stops applying when the key changes.
    # Gone when a job on that key succeeds, or the key is saved again or removed.
    op.create_table(
        "runpod_key_refusals",
        sa.Column("user_email", sa.Text(), primary_key=True),
        sa.Column("key_hash", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("refused_at", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("runpod_key_refusals")
