"""district features: assessments, risk snapshots, attendance letters, teacher email index

Revision ID: a7c3d9e1f2b4
Revises: fe7371f5ac6f
Create Date: 2026-12-12 21:00:00

Adds:
  * assessment          — CAASPP/CAST/ELPAC/local test results (assessments.csv)
  * risk_snapshot       — weekly Early Warning risk scores, for trends
  * letter_template     — admin-edited attendance letter wording (EN/ES per tier)
  * attendance_letter   — record of letters sent (also logged as an intervention)
  * absence.absence_type          — optional U/E/T attendance code
  * teacher.email_hash            — blind index linking Teacher-role logins to staff records
  * organization.show_assessments / show_lcap / truancy_tier{1,2,3}_threshold
"""
from alembic import op, context
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'a7c3d9e1f2b4'
down_revision = 'fe7371f5ac6f'
branch_labels = None
depends_on = None


def _backfill_teacher_email_hash():
    """Hash every existing Teacher email so current Teacher-role users are linked to their
    staff record without re-importing staff.csv. Same key/function as Teacher.email's setter."""
    if context.is_offline_mode():
        return
    from flask import current_app
    from application.utils import decrypt_mail_password, hash_email

    conn = op.get_bind()
    teacher = sa.table('teacher',
        sa.column('id', sa.Integer),
        sa.column('email_enc', sa.Text),
        sa.column('email_hash', sa.String),
    )
    data_key  = current_app.config['DATA_ENCRYPTION_KEY']
    index_key = current_app.config.get('BLIND_INDEX_KEY') or current_app.config['SECRET_KEY']
    updates = []
    for row in conn.execute(sa.select(teacher.c.id, teacher.c.email_enc)).fetchall():
        email = decrypt_mail_password(row.email_enc or '', data_key)
        if email:
            updates.append({'b_id': row.id, 'b_hash': hash_email(email, index_key)})
    if updates:
        conn.execute(
            teacher.update().where(teacher.c.id == sa.bindparam('b_id'))
                   .values(email_hash=sa.bindparam('b_hash')),
            updates,
        )


def upgrade():
    with op.batch_alter_table('organization') as batch_op:
        batch_op.add_column(sa.Column('show_assessments', sa.Boolean(), nullable=False, server_default='1'))
        batch_op.add_column(sa.Column('show_lcap', sa.Boolean(), nullable=False, server_default='1'))
        batch_op.add_column(sa.Column('truancy_tier1_threshold', sa.Integer(), nullable=False, server_default='3'))
        batch_op.add_column(sa.Column('truancy_tier2_threshold', sa.Integer(), nullable=False, server_default='5'))
        batch_op.add_column(sa.Column('truancy_tier3_threshold', sa.Integer(), nullable=False, server_default='8'))

    with op.batch_alter_table('absence') as batch_op:
        batch_op.add_column(sa.Column('absence_type', sa.String(length=1), nullable=True))

    with op.batch_alter_table('teacher') as batch_op:
        batch_op.add_column(sa.Column('email_hash', sa.String(length=64), nullable=True))
        batch_op.create_index('ix_teacher_email_hash', ['email_hash'], unique=False)

    op.create_table('assessment',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('student_id', sa.String(length=20), nullable=False),
        sa.Column('schoolyr', sa.String(length=9), nullable=False),
        sa.Column('site_id', sa.Integer(), nullable=True),
        sa.Column('grade', sa.String(length=5), nullable=True),
        sa.Column('test_name', sa.String(length=30), nullable=False),
        sa.Column('subject', sa.String(length=50), nullable=False),
        sa.Column('test_window', sa.String(length=20), nullable=False, server_default=''),
        sa.Column('test_date', sa.Date(), nullable=True),
        sa.Column('scale_score', sa.Float(), nullable=True),
        sa.Column('performance_level', sa.Integer(), nullable=True),
        sa.Column('dfs', sa.Float(), nullable=True),
        sa.ForeignKeyConstraint(['site_id'], ['site.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('student_id', 'schoolyr', 'test_name', 'subject', 'test_window',
                            name='uq_assessment_result'),
    )
    op.create_index('ix_assessment_student_id', 'assessment', ['student_id'], unique=False)
    op.create_index('ix_assessment_year_test', 'assessment', ['schoolyr', 'test_name', 'subject'], unique=False)

    op.create_table('risk_snapshot',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('student_id', sa.String(length=20), nullable=False),
        sa.Column('schoolyr', sa.String(length=9), nullable=False),
        sa.Column('site_id', sa.Integer(), nullable=True),
        sa.Column('snapshot_date', sa.Date(), nullable=False),
        sa.Column('risk_score', sa.Float(), nullable=False),
        sa.Column('attendance_score', sa.Float(), nullable=False),
        sa.Column('academic_score', sa.Float(), nullable=False),
        sa.Column('behavior_score', sa.Float(), nullable=False),
        sa.Column('absences', sa.Integer(), nullable=False),
        sa.Column('incidents', sa.Integer(), nullable=False),
        sa.Column('f_count', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['site_id'], ['site.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('student_id', 'schoolyr', 'snapshot_date', name='uq_risk_snapshot'),
    )
    op.create_index('ix_risk_snapshot_student_id', 'risk_snapshot', ['student_id'], unique=False)
    op.create_index('ix_risk_snapshot_year_date', 'risk_snapshot', ['schoolyr', 'snapshot_date'], unique=False)

    op.create_table('letter_template',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('tier', sa.Integer(), nullable=False),
        sa.Column('language', sa.String(length=2), nullable=False),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('tier', 'language', name='uq_letter_template'),
    )

    op.create_table('attendance_letter',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('student_id', sa.Integer(), nullable=False),
        sa.Column('schoolyr', sa.String(length=9), nullable=False),
        sa.Column('tier', sa.Integer(), nullable=False),
        sa.Column('language', sa.String(length=2), nullable=False),
        sa.Column('unexcused_count', sa.Integer(), nullable=False),
        sa.Column('sent_at', sa.DateTime(), nullable=False),
        sa.Column('sent_by_id', sa.Integer(), nullable=True),
        sa.Column('intervention_id', sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(['student_id'], ['student.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['sent_by_id'], ['user.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['intervention_id'], ['intervention.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_attendance_letter_student_id', 'attendance_letter', ['student_id'], unique=False)

    _backfill_teacher_email_hash()


def downgrade():
    op.drop_index('ix_attendance_letter_student_id', table_name='attendance_letter')
    op.drop_table('attendance_letter')
    op.drop_table('letter_template')
    op.drop_index('ix_risk_snapshot_year_date', table_name='risk_snapshot')
    op.drop_index('ix_risk_snapshot_student_id', table_name='risk_snapshot')
    op.drop_table('risk_snapshot')
    op.drop_index('ix_assessment_year_test', table_name='assessment')
    op.drop_index('ix_assessment_student_id', table_name='assessment')
    op.drop_table('assessment')

    with op.batch_alter_table('teacher') as batch_op:
        batch_op.drop_index('ix_teacher_email_hash')
        batch_op.drop_column('email_hash')

    with op.batch_alter_table('absence') as batch_op:
        batch_op.drop_column('absence_type')

    with op.batch_alter_table('organization') as batch_op:
        batch_op.drop_column('truancy_tier3_threshold')
        batch_op.drop_column('truancy_tier2_threshold')
        batch_op.drop_column('truancy_tier1_threshold')
        batch_op.drop_column('show_lcap')
        batch_op.drop_column('show_assessments')
