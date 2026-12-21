"""Remember the seller-confirmed review date and index customer feedback lookups."""

import sqlalchemy as sa
from alembic import op

revision = "0009_feedback_review"
down_revision = "0008_iteration2_agent_workbench"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_feedback", sa.Column("review_on", sa.String(10), nullable=True))
    op.create_index("ix_feedback_customer", "agent_feedback", ["tenant_id", "customer_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_feedback_customer", table_name="agent_feedback")
    op.drop_column("agent_feedback", "review_on")
