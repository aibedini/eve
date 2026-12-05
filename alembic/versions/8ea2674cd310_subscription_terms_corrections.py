"""Store signed panel expiry values for subscription corrections."""
from alembic import op
import sqlalchemy as sa

revision = '8ea2674cd310'
down_revision = '26713b0b96e2'
branch_labels = None
depends_on = None


def upgrade():
    # Fresh installs may already have these columns from metadata.create_all.
    columns = {col['name'] for col in sa.inspect(op.get_bind()).get_columns('renewal_events')}
    for name in ('previous_expiry_ms', 'new_expiry_ms'):
        if name not in columns:
            op.add_column('renewal_events', sa.Column(name, sa.BigInteger(), nullable=True))


def downgrade():
    with op.batch_alter_table('renewal_events') as batch:
        batch.drop_column('new_expiry_ms')
        batch.drop_column('previous_expiry_ms')
