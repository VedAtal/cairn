"""OAuth: apps that register themselves, and the codes and tokens users grant them"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'oauth_clients',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('info', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('approved_at', sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_oauth_clients')))
    with op.batch_alter_table('credentials') as batch_op:
        batch_op.add_column(sa.Column('client_id', sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column('detail', sa.JSON(), nullable=True))
        batch_op.create_foreign_key(batch_op.f('fk_credentials_client_id_oauth_clients'), 'oauth_clients',
                                    ['client_id'], ['id'], ondelete='CASCADE')
        batch_op.create_index(batch_op.f('ix_credentials_client_id'), ['client_id'], unique=False)


def downgrade() -> None:
    op.execute("DELETE FROM credentials WHERE client_id IS NOT NULL")
    with op.batch_alter_table('credentials') as batch_op:
        batch_op.drop_index(batch_op.f('ix_credentials_client_id'))
        batch_op.drop_constraint(batch_op.f('fk_credentials_client_id_oauth_clients'), type_='foreignkey')
        batch_op.drop_column('detail')
        batch_op.drop_column('client_id')
    op.drop_table('oauth_clients')
