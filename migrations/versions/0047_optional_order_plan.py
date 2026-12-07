"""Allow a verified external application to exist independently of a weekly plan."""

import sqlalchemy as sa
from alembic import op

revision = "0047_optional_order_plan"
down_revision = "0046_manual_decisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("external_subscriptions") as batch:
        batch.alter_column("weekly_plan_id", existing_type=sa.Text(), nullable=True)
    with op.batch_alter_table("subscription_confirmation_transaction_links") as batch:
        batch.alter_column("plan_linked_amount_minor", existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    if (
        op.get_bind()
        .execute(
            sa.text("SELECT 1 FROM external_subscriptions WHERE weekly_plan_id IS NULL LIMIT 1")
        )
        .first()
    ):
        raise RuntimeError("Cannot downgrade while external applications without plans exist")
    with op.batch_alter_table("external_subscriptions") as batch:
        batch.alter_column("weekly_plan_id", existing_type=sa.Text(), nullable=False)
    with op.batch_alter_table("subscription_confirmation_transaction_links") as batch:
        batch.alter_column("plan_linked_amount_minor", existing_type=sa.Integer(), nullable=False)
