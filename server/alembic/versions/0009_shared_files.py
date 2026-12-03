"""shared files: uploaders, the files ivrit.ai keeps in its own storage, their versions, consents

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-03

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0009"
down_revision: Union[str, None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Who may upload shared files, besides the admins (ADMIN_EMAILS).
    op.create_table(
        "uploaders",
        sa.Column("email", sa.Text(), primary_key=True),
        sa.Column("added_by", sa.Text(), nullable=False),
        sa.Column("added_at", sa.BigInteger(), nullable=False),
    )
    # A shared file. Its bytes are in object storage under shared/<id>/; code is its
    # link (/s/<code>). ready_at is null while it transcribes; failure_reason says why
    # it never will. A row exists only once its job was queued.
    op.create_table(
        "shared_files",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("code", sa.Text(), nullable=False, unique=True),
        sa.Column("uploader_email", sa.Text(), nullable=False),
        sa.Column("source_filename", sa.Text(), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("duration_seconds", sa.Float(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("ready_at", sa.BigInteger(), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("link_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("rights_confirmed_at", sa.BigInteger(), nullable=False),
        sa.Column("rights_text_version", sa.Text(), nullable=False),
        sa.Column("exported_at", sa.BigInteger(), nullable=True),
        sa.Column("exported_version", sa.Integer(), nullable=True),
        sa.Column("export_error", sa.Text(), nullable=True),
    )
    op.create_index("shared_files_uploader_idx", "shared_files", ["uploader_email"])
    # Every save of a shared file's edits: the primary key decides which save is next,
    # so two saves at once cannot both become the same version.
    op.create_table(
        "shared_versions",
        sa.Column("shared_id", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("base", sa.Integer(), nullable=False),
        sa.Column("object_key", sa.Text(), nullable=False),
        sa.Column("saved_by", sa.Text(), nullable=False),
        sa.Column("saved_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("shared_id", "version"),
    )
    # Agreements a user accepted (kind "dataset-license"), each version once.
    op.create_table(
        "consents",
        sa.Column("user_email", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.Column("accepted_at", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("user_email", "kind", "version"),
    )
    # Each uploader's hours for shared files: a fixed balance admins top up, spent by
    # uploads, never refilled on its own.
    op.create_table(
        "shared_balance",
        sa.Column("email", sa.Text(), primary_key=True),
        sa.Column("seconds_remaining", sa.Float(), nullable=False),
        sa.Column("updated_at", sa.BigInteger(), nullable=False),
    )
    # Every top-up (or removal) of a balance: who, how much, why.
    op.create_table(
        "shared_hours_grants",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("seconds", sa.Float(), nullable=False),
        sa.Column("granted_by", sa.Text(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("granted_at", sa.BigInteger(), nullable=False),
    )
    op.create_index("shared_hours_grants_email_idx", "shared_hours_grants", ["email"])
    # A stable stand-in for a person in exports, so the dataset never names them.
    op.create_table(
        "pseudonyms",
        sa.Column("email", sa.Text(), primary_key=True),
        sa.Column("pseudonym", sa.Text(), nullable=False, unique=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("pseudonyms")
    op.drop_index("shared_hours_grants_email_idx", table_name="shared_hours_grants")
    op.drop_table("shared_hours_grants")
    op.drop_table("shared_balance")
    op.drop_table("consents")
    op.drop_table("shared_versions")
    op.drop_index("shared_files_uploader_idx", table_name="shared_files")
    op.drop_table("shared_files")
    op.drop_table("uploaders")
