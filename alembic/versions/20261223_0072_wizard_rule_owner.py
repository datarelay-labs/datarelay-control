"""Record which Stream data-protection rules the Stream Wizard owns."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_0072_wizard_rule_owner"
down_revision = "20261216_0071_mcp_sched_network"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "stream_wizard_rule_owners",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "stream_id",
            sa.Integer(),
            sa.ForeignKey("streams.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("rule_kind", sa.String(32), nullable=False),
        sa.Column("rule_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "rule_kind IN ('protection', 'policy', 'classification')",
            name="ck_stream_wizard_rule_owners_kind",
        ),
        sa.UniqueConstraint("rule_kind", "rule_id", name="uq_stream_wizard_rule_owners_kind_rule"),
    )
    op.create_index("ix_stream_wizard_rule_owners_stream_id", "stream_wizard_rule_owners", ["stream_id"])


def downgrade():
    # Ownership is advisory: without it Edit Stream refuses to replace the rules,
    # which is the behaviour before this revision. The rules themselves stay.
    op.drop_index("ix_stream_wizard_rule_owners_stream_id", table_name="stream_wizard_rule_owners")
    op.drop_table("stream_wizard_rule_owners")
