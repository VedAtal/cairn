"""typed entries (rules, sections, status, artifacts), page bindings, sessions on changes"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None

ID = sa.BigInteger().with_variant(sa.Integer(), 'sqlite')


def upgrade() -> None:
    op.add_column('entries', sa.Column('meta', sa.JSON(), nullable=True))
    op.add_column('entries', sa.Column('draft', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('entries', sa.Column('reviewed_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('entries', sa.Column('reviewed_by', ID, nullable=True))
    op.add_column('entry_revisions', sa.Column('meta', sa.JSON(), nullable=True))
    op.add_column('nodes', sa.Column('binds', sa.JSON(), nullable=False, server_default=sa.text("'[]'")))
    op.add_column('change_log', sa.Column('session', sa.String(length=64), nullable=True))
    op.add_column('change_log', sa.Column('agent', sa.String(length=64), nullable=True))
    op.create_index(op.f('ix_change_log_session'), 'change_log', ['session'], unique=False)
    op.execute("UPDATE entries SET type = 'rule' WHERE type = 'practice'")
    op.execute("UPDATE entry_revisions SET type = 'rule' WHERE type = 'practice'")
    # Entries written before review existed went live as they were; only later agent writes await review.
    op.execute("UPDATE entries SET reviewed_at = updated_at")


def downgrade() -> None:
    op.execute("UPDATE entry_revisions SET type = 'practice' WHERE type = 'rule'")
    op.execute("UPDATE entries SET type = 'practice' WHERE type = 'rule'")
    op.drop_index(op.f('ix_change_log_session'), table_name='change_log')
    for table, column in (('change_log', 'agent'), ('change_log', 'session'), ('nodes', 'binds'),
                          ('entry_revisions', 'meta'), ('entries', 'reviewed_by'), ('entries', 'reviewed_at'),
                          ('entries', 'draft'), ('entries', 'meta')):
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_column(column)
