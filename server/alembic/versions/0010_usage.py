"""the Android app's usage: opens and notifications (usage.py)

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-13

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0010"
down_revision: Union[str, None] = "0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # One row an event, as the app reported it: kind is "open", "notification_shown" or
    # "notification_tapped"; notification, for the last two, is which (never its
    # content). day is the event's date in Israel, so a day's counts need no time zone
    # arithmetic in SQL. install_id is a random id the app made when installed;
    # user_email is the account, when signed in. Kept 13 months (usage.RETENTION_DAYS).
    op.create_table(
        "usage_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("at", sa.BigInteger(), nullable=False),
        sa.Column("day", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("notification", sa.Text(), nullable=True),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("app_version", sa.Text(), nullable=True),
        sa.Column("install_id", sa.Text(), nullable=False),
        sa.Column("user_email", sa.Text(), nullable=True),
    )
    op.create_index("usage_events_day", "usage_events", ["day"])
    op.create_index("usage_events_install", "usage_events", ["install_id"])
    op.create_index("usage_events_user", "usage_events", ["user_email"])
    # What is left of a day once its events are past 13 months: totals, no one in them.
    # kind "*" counts the day's installs and accounts across every kind; notification
    # is "" where it does not apply (part of the key).
    op.create_table(
        "usage_daily",
        sa.Column("day", sa.Text(), primary_key=True),
        sa.Column("kind", sa.Text(), primary_key=True),
        sa.Column("notification", sa.Text(), primary_key=True),
        sa.Column("events", sa.Integer(), nullable=False),
        sa.Column("installs", sa.Integer(), nullable=False),
        sa.Column("accounts", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("usage_daily")
    op.drop_index("usage_events_user", table_name="usage_events")
    op.drop_index("usage_events_install", table_name="usage_events")
    op.drop_index("usage_events_day", table_name="usage_events")
    op.drop_table("usage_events")
