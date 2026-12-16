"""Bind restricted MCP scheduled runtime to a server-owned network profile."""
from alembic import op
import sqlalchemy as sa

revision = "20261216_0071_mcp_sched_network"
down_revision = "20261101_0069_route_name"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("streams", sa.Column("mcp_scheduled_network_digest", sa.String(64), nullable=True))


def downgrade():
    # Losing the field would silently remove the restricted transport gate.
    if op.get_bind().execute(sa.text(
        "SELECT 1 FROM streams WHERE mcp_scheduled_network_digest IS NOT NULL LIMIT 1"
    )).first() is not None:
        raise RuntimeError("Restricted scheduled runtime bindings must be resolved before downgrade")
    op.drop_column("streams", "mcp_scheduled_network_digest")
