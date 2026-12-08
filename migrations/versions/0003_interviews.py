"""Persist interview sessions, questions, answers, evaluations, and reports."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0003_interviews"
down_revision = "0002_stage4"
branch_labels = None
depends_on = None


def upgrade():
    document = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    op.create_table('interview_sessions',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('thread_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('request_id', sa.String(length=32), nullable=False),
        sa.Column('chat_session_id', sa.String(length=64), nullable=True),
        sa.Column('resume_id', sa.String(length=64), nullable=False),
        sa.Column('resume_revision', sa.Integer(), nullable=False),
        sa.Column('role', sa.String(length=160), nullable=False),
        sa.Column('mode', sa.String(length=20), nullable=False),
        sa.Column('interview_type', sa.String(length=20), nullable=False),
        sa.Column('question_count', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('input_data', document, nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('elapsed_seconds', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("interview_type IN ('mixed', 'technical', 'project')", name=op.f('ck_interview_sessions_interview_type')),
        sa.CheckConstraint("mode IN ('simulation', 'practice')", name=op.f('ck_interview_sessions_mode')),
        sa.CheckConstraint("status IN ('in_progress', 'paused', 'completed')", name=op.f('ck_interview_sessions_status')),
        sa.CheckConstraint('question_count BETWEEN 2 AND 8', name=op.f('ck_interview_sessions_question_count')),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_interview_sessions_user_id_users'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_interview_sessions')),
        sa.UniqueConstraint('thread_id', name=op.f('uq_interview_sessions_thread_id')),
        sa.UniqueConstraint('user_id', 'request_id', name=op.f('uq_interview_sessions_user_id'))
    )
    op.create_index('ix_interview_sessions_owner_updated', 'interview_sessions', ['user_id', 'updated_at'], unique=False)
    op.create_table('interview_questions',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('session_id', sa.String(length=64), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('prompt', sa.Text(), nullable=False),
        sa.Column('source', sa.String(length=10), nullable=False),
        sa.Column('details', document, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(['session_id'], ['interview_sessions.id'], name=op.f('fk_interview_questions_session_id_interview_sessions'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_interview_questions')),
        sa.UniqueConstraint('session_id', 'position', name=op.f('uq_interview_questions_session_id'))
    )
    op.create_table('interview_reports',
        sa.Column('session_id', sa.String(length=64), nullable=False),
        sa.Column('details', document, nullable=False),
        sa.Column('pdf_key', sa.String(length=200), nullable=False),
        sa.Column('learning_plan', document, nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(['session_id'], ['interview_sessions.id'], name=op.f('fk_interview_reports_session_id_interview_sessions'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('session_id', name=op.f('pk_interview_reports'))
    )
    op.create_table('interview_answers',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('question_id', sa.String(length=64), nullable=False),
        sa.Column('followup_index', sa.Integer(), nullable=False),
        sa.Column('prompt', sa.Text(), nullable=False),
        sa.Column('kind', sa.String(length=32), nullable=False),
        sa.Column('outcome', sa.String(length=20), nullable=False),
        sa.Column('original_answer', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("outcome IN ('answered', 'skipped', 'unanswered')", name=op.f('ck_interview_answers_outcome')),
        sa.ForeignKeyConstraint(['question_id'], ['interview_questions.id'], name=op.f('fk_interview_answers_question_id_interview_questions'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_interview_answers')),
        sa.UniqueConstraint('question_id', 'followup_index', name=op.f('uq_interview_answers_question_id'))
    )
    op.create_table('interview_evaluations',
        sa.Column('answer_id', sa.String(length=64), nullable=False),
        sa.Column('score', sa.Integer(), nullable=False),
        sa.Column('details', document, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(['answer_id'], ['interview_answers.id'], name=op.f('fk_interview_evaluations_answer_id_interview_answers'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('answer_id', name=op.f('pk_interview_evaluations'))
    )


def downgrade():
    op.drop_table('interview_evaluations')
    op.drop_table('interview_answers')
    op.drop_table('interview_reports')
    op.drop_table('interview_questions')
    op.drop_index('ix_interview_sessions_owner_updated', table_name='interview_sessions')
    op.drop_table('interview_sessions')
