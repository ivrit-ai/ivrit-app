"""short recordings transcribed twice on the phone, Turbo and the zipformer: how far apart
(compare.py); and settings admins change (app_settings)

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-18

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0012"
down_revision: Union[str, None] = "0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # One row a recording the phone transcribed with both models: numbers only, never
    # its words, and no one in it (no account, no install). model is Turbo's size
    # (q8_0, q4_0), processor "gpu" or "cpu" (gpu: which), other_model the one compared
    # with; words and other_words each one's count, edits the word-level edit distance
    # between them, wer edits over Turbo's words. day is the date in Israel.
    op.create_table(
        "model_comparisons",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("at", sa.BigInteger(), nullable=False),
        sa.Column("day", sa.Text(), nullable=False),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("app_version", sa.Text(), nullable=True),
        sa.Column("device", sa.Text(), nullable=False),
        sa.Column("soc", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("processor", sa.Text(), nullable=True),
        sa.Column("gpu", sa.Text(), nullable=True),
        sa.Column("beams", sa.Integer(), nullable=True),
        sa.Column("other_model", sa.Text(), nullable=False),
        sa.Column("audio_seconds", sa.Float(), nullable=False),
        sa.Column("seconds", sa.Float(), nullable=True),
        sa.Column("other_seconds", sa.Float(), nullable=True),
        sa.Column("words", sa.Integer(), nullable=False),
        sa.Column("other_words", sa.Integer(), nullable=False),
        sa.Column("edits", sa.Integer(), nullable=False),
        sa.Column("wer", sa.Float(), nullable=False),
    )
    op.create_index("model_comparisons_day", "model_comparisons", ["day"])
    # A setting admins change from the admin page, by name: its value as JSON, who set
    # it and when. A setting with no row has its default (in the code that reads it).
    op.create_table(
        "app_settings",
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("set_by", sa.Text(), nullable=False),
        sa.Column("set_at", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("app_settings")
    op.drop_index("model_comparisons_day", table_name="model_comparisons")
    op.drop_table("model_comparisons")
