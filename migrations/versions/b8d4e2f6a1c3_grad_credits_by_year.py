"""graduation credits by school year; Algebra I no longer matches Algebra II

Revision ID: b8d4e2f6a1c3
Revises: a7c3d9e1f2b4
Create Date: 2026-12-13 10:00:00

* student_subject_credits.schoolyr — the credits cache is now kept per school year, so a past
  year's Graduation Status counts only credits earned through that year. The cache is cleared
  here; the app rebuilds it from the grade table on the next Graduation Status view.
* graduation_requirement defaults — rows still exactly as seeded get the corrected defaults:
  'Algebra I' excludes 'Algebra II'/'Algebra 2' (so those count as Mathematics); 'Mathematics'
  (the 20 credits beyond Algebra I) is paced from 10th grade, since 9th grade is Algebra I;
  'Visual/Performing Arts & World Language' (one course, any year) is paced over 11th-12th.
  Rows a district has edited are left alone.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'b8d4e2f6a1c3'
down_revision = 'a7c3d9e1f2b4'
branch_labels = None
depends_on = None


def upgrade():
    op.execute('DELETE FROM student_subject_credits')
    with op.batch_alter_table('student_subject_credits') as batch_op:
        batch_op.add_column(sa.Column('schoolyr', sa.String(length=9), nullable=False, server_default=''))
        batch_op.drop_constraint('uq_student_subject', type_='unique')
        batch_op.create_unique_constraint('uq_student_subject_yr', ['student_id', 'subject_name', 'schoolyr'])

    op.execute(
        "UPDATE graduation_requirement SET name_exclude_keywords = 'Algebra II,Algebra 2' "
        "WHERE subject_name = 'Algebra I' AND name_keywords = 'Algebra' "
        "AND (name_exclude_keywords IS NULL OR name_exclude_keywords = '')"
    )
    op.execute(
        "UPDATE graduation_requirement SET start_grade = '10' "
        "WHERE subject_name = 'Mathematics' AND start_grade = '9' AND end_grade = '12' "
        "AND credits_required = 20 AND departments = 'Mathematics' "
        "AND (name_keywords IS NULL OR name_keywords = '')"
    )
    op.execute(
        "UPDATE graduation_requirement SET start_grade = '11' "
        "WHERE subject_name = 'Visual/Performing Arts & World Language' AND start_grade = '9' "
        "AND end_grade = '12' AND credits_required = 10 AND departments = 'Art,Music,Foreign Language'"
    )


def downgrade():
    op.execute('DELETE FROM student_subject_credits')
    with op.batch_alter_table('student_subject_credits') as batch_op:
        batch_op.drop_constraint('uq_student_subject_yr', type_='unique')
        batch_op.create_unique_constraint('uq_student_subject', ['student_id', 'subject_name'])
        batch_op.drop_column('schoolyr')
