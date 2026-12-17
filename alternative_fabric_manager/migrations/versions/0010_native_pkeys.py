"""UFM's native pkey API: its pkeys and their members

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-17
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    # Each step checks first, since MariaDB commits each DDL statement. New
    # tables, which the previous version never reads.
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("native_pkeys"):
        op.create_table(
            "native_pkeys",
            sa.Column("pkey", sa.Integer(), autoincrement=False, nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("ip_over_ib", sa.Boolean(), nullable=False),
            sa.Column("removing", sa.Boolean(), nullable=False),
            sa.Column("generation", sa.BigInteger(), nullable=False),
            sa.Column("job_id", sa.BigInteger(), nullable=True),
            sa.PrimaryKeyConstraint("pkey"),
        )
    if not inspector.has_table("native_members"):
        op.create_table(
            "native_members",
            sa.Column("pkey", sa.Integer(), autoincrement=False, nullable=False),
            sa.Column("guid", sa.String(length=16), nullable=False),
            sa.Column("membership", sa.String(length=16), nullable=False),
            sa.Column("held", sa.String(length=16), nullable=True),
            sa.Column("index0", sa.Boolean(), nullable=False),
            sa.Column("removing", sa.Boolean(), nullable=False),
            sa.Column("job_id", sa.BigInteger(), nullable=True),
            sa.ForeignKeyConstraint(
                ["pkey"], ["native_pkeys.pkey"], ondelete="CASCADE"
            ),
            sa.PrimaryKeyConstraint("pkey", "guid"),
            # In the table's definition, so that both are made or neither
            sa.Index("ix_native_members_guid", "guid"),
        )


def downgrade():
    op.drop_table("native_members")
    op.drop_table("native_pkeys")
