"""knowledge base schema

Revision ID: 0002_stage4
Revises: 0001_stage3
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.models.vector import Vector

revision = '0002_stage4'
down_revision = '0001_stage3'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('knowledge_bases',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('name', sa.String(length=200), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_knowledge_bases_user_id_users'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_knowledge_bases')),
        sa.UniqueConstraint('id', 'user_id', name='uq_knowledge_bases_id_user_id'),
        sa.UniqueConstraint('user_id', name=op.f('uq_knowledge_bases_user_id'))
    )
    op.create_table('knowledge_documents',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('knowledge_base_id', sa.String(length=64), nullable=False),
        sa.Column('user_id', sa.String(length=64), nullable=False),
        sa.Column('filename', sa.String(length=255), nullable=False),
        sa.Column('topic', sa.String(length=100), nullable=True),
        sa.Column('media_type', sa.String(length=100), nullable=False),
        sa.Column('storage_key', sa.String(length=512), nullable=False),
        sa.Column('sha256', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=20), server_default='pending', nullable=False),
        sa.Column('page_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('chunk_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('parse_info', sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql'), nullable=False),
        sa.Column('embedding_model', sa.String(length=200), nullable=True),
        sa.Column('embedding_dimensions', sa.Integer(), nullable=True),
        sa.Column('indexed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('error_summary', sa.Text(), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status <> 'ready' OR embedding_model IS NOT NULL", name=op.f('ck_knowledge_documents_ready_model')),
        sa.CheckConstraint("status IN ('pending', 'processing', 'ready', 'failed')", name=op.f('ck_knowledge_documents_status')),
        sa.CheckConstraint('(embedding_model IS NULL AND embedding_dimensions IS NULL) OR (embedding_model IS NOT NULL AND embedding_dimensions IS NOT NULL AND embedding_dimensions = 1024)', name=op.f('ck_knowledge_documents_embedding_config')),
        sa.CheckConstraint('page_count >= 0 AND chunk_count >= 0', name=op.f('ck_knowledge_documents_counts')),
        sa.ForeignKeyConstraint(['knowledge_base_id', 'user_id'], ['knowledge_bases.id', 'knowledge_bases.user_id'], name=op.f('fk_knowledge_documents_knowledge_base_id_knowledge_bases'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_knowledge_documents')),
        sa.UniqueConstraint('knowledge_base_id', 'sha256', name='uq_knowledge_documents_base_sha256'),
        sa.UniqueConstraint('storage_key', name=op.f('uq_knowledge_documents_storage_key'))
    )
    op.create_index('ix_knowledge_documents_user_status', 'knowledge_documents', ['user_id', 'status'], unique=False)
    op.create_table('knowledge_chunks',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('document_id', sa.String(length=64), nullable=False),
        sa.Column('chunk_index', sa.Integer(), nullable=False),
        sa.Column('parent_id', sa.String(length=64), nullable=True),
        sa.Column('chunk_type', sa.String(length=30), nullable=False),
        sa.Column('content', sa.Text(), nullable=False),
        sa.Column('question_number', sa.String(length=100), nullable=True),
        sa.Column('section_path', sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql'), nullable=False),
        sa.Column('page_start', sa.Integer(), nullable=True),
        sa.Column('page_end', sa.Integer(), nullable=True),
        sa.Column('source_regions', sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql'), nullable=False),
        sa.Column('chunking_version', sa.String(length=64), nullable=False),
        sa.Column('embedding', sa.JSON(none_as_null=True).with_variant(Vector(1024), 'postgresql'), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint('(page_start IS NULL AND page_end IS NULL) OR (page_start IS NOT NULL AND page_end IS NOT NULL AND page_start >= 1 AND page_end >= page_start)', name=op.f('ck_knowledge_chunks_page_range')),
        sa.CheckConstraint('chunk_index >= 0', name=op.f('ck_knowledge_chunks_chunk_index')),
        sa.CheckConstraint('parent_id IS NULL OR parent_id <> id', name=op.f('ck_knowledge_chunks_parent')),
        sa.ForeignKeyConstraint(['document_id', 'parent_id'], ['knowledge_chunks.document_id', 'knowledge_chunks.id'], name='fk_knowledge_chunks_document_parent', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['document_id'], ['knowledge_documents.id'], name=op.f('fk_knowledge_chunks_document_id_knowledge_documents'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_knowledge_chunks')),
        sa.UniqueConstraint('document_id', 'chunk_index', name='uq_knowledge_chunks_document_index'),
        sa.UniqueConstraint('document_id', 'id', name='uq_knowledge_chunks_document_id')
    )
    op.create_table('knowledge_index_jobs',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('document_id', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=20), server_default='queued', nullable=False),
        sa.Column('progress', sa.Integer(), server_default='0', nullable=False),
        sa.Column('retry_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('error_summary', sa.Text(), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status IN ('queued', 'running', 'succeeded', 'failed')", name=op.f('ck_knowledge_index_jobs_status')),
        sa.CheckConstraint('progress BETWEEN 0 AND 100 AND retry_count >= 0', name=op.f('ck_knowledge_index_jobs_progress')),
        sa.ForeignKeyConstraint(['document_id'], ['knowledge_documents.id'], name=op.f('fk_knowledge_index_jobs_document_id_knowledge_documents'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_knowledge_index_jobs'))
    )
    op.create_index('ix_knowledge_index_jobs_document_id', 'knowledge_index_jobs', ['document_id'], unique=False)
    op.create_index('uq_knowledge_index_jobs_active_document', 'knowledge_index_jobs', ['document_id'], unique=True, postgresql_where=sa.text("status IN ('queued', 'running')"), sqlite_where=sa.text("status IN ('queued', 'running')"))
    op.create_table('knowledge_pages',
        sa.Column('id', sa.String(length=64), nullable=False),
        sa.Column('document_id', sa.String(length=64), nullable=False),
        sa.Column('page_number', sa.Integer(), nullable=False),
        sa.Column('page_type', sa.String(length=30), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('extracted_text', sa.Text(), nullable=False),
        sa.Column('layout', sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint('page_number >= 1', name=op.f('ck_knowledge_pages_page_number')),
        sa.ForeignKeyConstraint(['document_id'], ['knowledge_documents.id'], name=op.f('fk_knowledge_pages_document_id_knowledge_documents'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_knowledge_pages')),
        sa.UniqueConstraint('document_id', 'page_number', name='uq_knowledge_pages_document_page')
    )


def downgrade():
    op.drop_table('knowledge_pages')
    op.drop_index('uq_knowledge_index_jobs_active_document', table_name='knowledge_index_jobs')
    op.drop_index('ix_knowledge_index_jobs_document_id', table_name='knowledge_index_jobs')
    op.drop_table('knowledge_index_jobs')
    op.drop_table('knowledge_chunks')
    op.drop_index('ix_knowledge_documents_user_status', table_name='knowledge_documents')
    op.drop_table('knowledge_documents')
    op.drop_table('knowledge_bases')
