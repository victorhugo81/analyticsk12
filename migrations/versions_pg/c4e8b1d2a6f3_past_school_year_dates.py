"""past school year dates

Revision ID: c4e8b1d2a6f3
Revises: 9f1c0a5e7d20
Create Date: 2026-12-28

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c4e8b1d2a6f3'
down_revision = '9f1c0a5e7d20'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('school_calendar',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('schoolyr', sa.String(length=9), nullable=False),
    sa.Column('first_day', sa.Date(), nullable=False),
    sa.Column('last_day', sa.Date(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('schoolyr', name='uq_school_calendar_schoolyr')
    )


def downgrade():
    op.drop_table('school_calendar')
