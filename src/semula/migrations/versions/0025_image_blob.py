"""Image bytes from parked requests, by hash (ADR-0015).

Revision ID: 0025
Revises: 0024
"""

import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "image_blob",
        sa.Column("workspace_id", sa.Text, nullable=False),
        sa.Column("sha256", sa.Text, nullable=False),
        sa.Column("media_type", sa.Text, nullable=False),
        sa.Column("size", sa.Integer, nullable=False),
        sa.Column("data", sa.LargeBinary, nullable=False),
        sa.Column("created_at", sa.Text, nullable=False),
        sa.Column("last_used_at", sa.Text, nullable=False),
        sa.PrimaryKeyConstraint("workspace_id", "sha256", name="pk_image_blob"),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspace.id"], ondelete="CASCADE", name="fk_image_blob_workspace"
        ),
    )
    op.create_index("idx_image_blob_used", "image_blob", ["workspace_id", "last_used_at"])
    op.add_column("pending", sa.Column("images", sa.Text))
    if op.get_bind().dialect.name == "postgresql":
        setting = "current_setting('semula.workspace_id', true)"
        op.execute("ALTER TABLE image_blob ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY semula_tenant ON image_blob "
            f"USING (workspace_id = {setting}) WITH CHECK (workspace_id = {setting})"
        )


def downgrade() -> None:
    raise NotImplementedError("There is no downgrade (docs/guide/upgrade-and-backup.md).")
