"""Store short-retention BNQO samples and bounded capacity test results."""

import sqlalchemy as sa
from alembic import op

revision = '91d4a602bc83'
down_revision = '8ea2674cd310'
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table('bnqo_network_samples'):
        op.create_table(
            'bnqo_network_samples',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('agent_id', sa.Integer(), sa.ForeignKey('bnqo_agents.id', ondelete='CASCADE'),
                      nullable=False),
            sa.Column('sampled_at', sa.DateTime(), nullable=False),
            sa.Column('received_at', sa.DateTime(), nullable=False),
            sa.Column('data_json', sa.Text(), nullable=False),
        )
        op.create_index('ix_bnqo_network_samples_sampled_at', 'bnqo_network_samples', ['sampled_at'])
        op.create_index('ix_bnqo_network_agent_sampled', 'bnqo_network_samples', ['agent_id', 'sampled_at'])
    # Fresh installations may already have the current schema via db.create_all.
    columns = {column['name'] for column in inspector.get_columns('bnqo_jobs')}
    if 'capacity_link_id' not in columns:
        with op.batch_alter_table('bnqo_jobs') as batch:
            batch.add_column(sa.Column('capacity_link_id', sa.Integer()))
            batch.add_column(sa.Column('result_json', sa.Text()))
            batch.create_foreign_key('fk_bnqo_jobs_capacity_link', 'bnqo_links',
                                     ['capacity_link_id'], ['id'], ondelete='CASCADE')
            batch.create_index('ix_bnqo_jobs_capacity_link_id', ['capacity_link_id'])
    columns = {column['name'] for column in inspector.get_columns('bnqo_service_probes')}
    if 'agent_id' not in columns:
        with op.batch_alter_table('bnqo_service_probes') as batch:
            batch.add_column(sa.Column('agent_id', sa.Integer()))
            batch.add_column(sa.Column('response_ms', sa.Float()))
            batch.add_column(sa.Column('download_mbps', sa.Float()))
            batch.create_foreign_key('fk_bnqo_service_probe_agent', 'bnqo_agents',
                                     ['agent_id'], ['id'], ondelete='SET NULL')


def downgrade():
    with op.batch_alter_table('bnqo_service_probes') as batch:
        batch.drop_constraint('fk_bnqo_service_probe_agent', type_='foreignkey')
        batch.drop_column('agent_id')
        batch.drop_column('response_ms')
        batch.drop_column('download_mbps')
    with op.batch_alter_table('bnqo_jobs') as batch:
        batch.drop_index('ix_bnqo_jobs_capacity_link_id')
        batch.drop_constraint('fk_bnqo_jobs_capacity_link', type_='foreignkey')
        batch.drop_column('result_json')
        batch.drop_column('capacity_link_id')
    op.drop_table('bnqo_network_samples')
