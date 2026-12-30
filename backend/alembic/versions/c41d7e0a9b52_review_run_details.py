"""review run details

Revision ID: c41d7e0a9b52
Revises: bab1bdff6ea7

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c41d7e0a9b52'
down_revision: Union[str, Sequence[str], None] = 'bab1bdff6ea7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

RUN_COLUMNS = [
    ('base_sha', sa.String(length=100)),
    ('base_branch', sa.String(length=255)),
    ('mode', sa.String(length=20)),
    ('prompt_tokens', sa.Integer()),
    ('completion_tokens', sa.Integer()),
    ('llm_seconds', sa.Float()),
    ('cost_usd', sa.Float()),
]
FINDING_COLUMNS = [
    ('category', sa.String(length=20)),
    ('confidence', sa.Float()),
    ('evidence', sa.Text()),
]


def upgrade() -> None:
    # All nullable, so rows and code from before this migration keep working.
    for name, kind in RUN_COLUMNS:
        op.add_column('review_runs', sa.Column(name, kind, nullable=True))
    for name, kind in FINDING_COLUMNS:
        op.add_column('review_findings', sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    for name, _ in reversed(FINDING_COLUMNS):
        op.drop_column('review_findings', name)
    for name, _ in reversed(RUN_COLUMNS):
        op.drop_column('review_runs', name)
