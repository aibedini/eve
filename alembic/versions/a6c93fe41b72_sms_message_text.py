"""Retain the submitted text on renewal-reminder SMS audit rows."""

from alembic import op
import sqlalchemy as sa

revision = 'a6c93fe41b72'
down_revision = '8ea2674cd310'
branch_labels = None
depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns('sms_send_log')
    if not any(column['name'] == 'message_text' for column in columns):
        op.add_column('sms_send_log', sa.Column('message_text', sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table('sms_send_log') as batch:
        batch.drop_column('message_text')
