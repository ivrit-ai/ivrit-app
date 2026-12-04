"""shared files: the files ivrit.ai keeps in its own storage, their versions, consents; quota caps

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
    # A shared file. Its bytes are in object storage under shared/<id>/; code is its
    # link (/s/<code>). origin: "upload" (transcribed for sharing), "drive" or "device"
    # (a transcript the user had, shared as it was). ready_at is null while it
    # transcribes; failure_reason says why it never will. An uploaded file's row exists
    # only once its job was queued.
    op.create_table(
        "shared_files",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("code", sa.Text(), nullable=False, unique=True),
        sa.Column("uploader_email", sa.Text(), nullable=False),
        sa.Column("source_filename", sa.Text(), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("duration_seconds", sa.Float(), nullable=False),
        sa.Column("origin", sa.Text(), nullable=False),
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
    # Weekly quota caps admins raised for someone: the list the admin page shows, and
    # who set each and why. The hub's bucket (or quota_buckets, without a hub) is what
    # enforces it.
    op.create_table(
        "quota_caps",
        sa.Column("email", sa.Text(), primary_key=True),
        sa.Column("cap_seconds", sa.Float(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("set_by", sa.Text(), nullable=False),
        sa.Column("set_at", sa.BigInteger(), nullable=False),
    )
    # A stable stand-in for a person in exports, so the dataset never names them.
    op.create_table(
        "pseudonyms",
        sa.Column("email", sa.Text(), primary_key=True),
        sa.Column("pseudonym", sa.Text(), nullable=False, unique=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("pseudonyms")
    op.drop_table("quota_caps")
    op.drop_table("consents")
    op.drop_table("shared_versions")
    op.drop_index("shared_files_uploader_idx", table_name="shared_files")
    op.drop_table("shared_files")
