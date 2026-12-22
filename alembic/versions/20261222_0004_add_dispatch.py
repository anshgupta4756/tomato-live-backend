"""Add dispatch offers and jobs."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261222_0004"
down_revision = "20261222_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "offers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "order_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("orders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "rider_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("responded_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING','ACCEPTED','EXPIRED','CANCELLED')", name="ck_offers_status"
        ),
        sa.UniqueConstraint("order_id", "rider_id", name="uq_offers_order_rider"),
    )
    op.create_index("ix_offers_rider_status", "offers", ["rider_id", "status"])
    op.create_index("ix_offers_order_id", "offers", ["order_id"])
    op.execute(
        "CREATE UNIQUE INDEX uq_offers_pending_order ON offers(order_id) WHERE status='PENDING'"
    )

    op.create_table(
        "dispatch_jobs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "order_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("orders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column(
            "run_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('QUEUED','PROCESSING','DONE','EXHAUSTED')", name="ck_dispatch_jobs_status"
        ),
    )
    op.create_index("ix_dispatch_jobs_status_run_at", "dispatch_jobs", ["status", "run_at"])
    op.execute(
        "CREATE UNIQUE INDEX uq_dispatch_jobs_active_order "
        "ON dispatch_jobs(order_id) "
        "WHERE status IN ('QUEUED','PROCESSING')"
    )


def downgrade() -> None:
    op.drop_index("ix_dispatch_jobs_status_run_at", table_name="dispatch_jobs")
    op.drop_table("dispatch_jobs")
    op.drop_index("ix_offers_order_id", table_name="offers")
    op.drop_index("ix_offers_rider_status", table_name="offers")
    op.drop_table("offers")
