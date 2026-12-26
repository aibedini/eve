"""Store the reachability of each server from Iran and abroad."""

import sqlalchemy as sa
from alembic import op

revision = 'a7d3e9c41f20'
down_revision = '91d4a602bc83'
branch_labels = None
depends_on = None


def upgrade():
    # Fresh installations may already have the table via db.create_all.
    if sa.inspect(op.get_bind()).has_table('server_reachability'):
        return
    op.create_table(
        'server_reachability',
        sa.Column('server_id', sa.Integer(), sa.ForeignKey('servers.id', ondelete='CASCADE'),
                  primary_key=True),
        sa.Column('state', sa.String(20)),
        sa.Column('candidate', sa.String(20)),
        sa.Column('candidate_rounds', sa.Integer()),
        sa.Column('since', sa.DateTime()),
        sa.Column('checked_at', sa.DateTime()),
        sa.Column('next_check_at', sa.DateTime()),
        sa.Column('alerted_state', sa.String(20)),
        sa.Column('notice_mode', sa.String(20), nullable=False, server_default='auto'),
        sa.Column('evidence_json', sa.Text()),
        sa.Column('first_candidate_at', sa.DateTime()),
    )


def downgrade():
    op.drop_table('server_reachability')
