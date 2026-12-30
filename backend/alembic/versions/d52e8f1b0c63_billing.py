"""prepaid credits

Revision ID: d52e8f1b0c63
Revises: c41d7e0a9b52

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd52e8f1b0c63'
down_revision: Union[str, Sequence[str], None] = 'c41d7e0a9b52'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'credit_accounts',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('github_account_id', sa.BigInteger(), nullable=False, unique=True),
        sa.Column('balance', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('activated_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.CheckConstraint('balance >= 0', name='ck_credit_accounts_balance'),
    )
    op.create_table(
        'payment_orders',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('provider_order_id', sa.String(length=64), nullable=False, unique=True),
        sa.Column('provider_payment_id', sa.String(length=64), nullable=True),
        sa.Column('account_id', sa.Integer(), sa.ForeignKey('credit_accounts.id'), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('credits', sa.Integer(), nullable=False),
        sa.Column('amount', sa.Integer(), nullable=False),
        sa.Column('currency', sa.String(length=3), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('paid_at', sa.DateTime(), nullable=True),
    )
    op.create_index('ix_payment_orders_account_id', 'payment_orders', ['account_id'])
    op.create_table(
        'credit_entries',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('account_id', sa.Integer(), sa.ForeignKey('credit_accounts.id'), nullable=False),
        sa.Column('amount', sa.Integer(), nullable=False),
        sa.Column('balance_after', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=20), nullable=False),
        sa.Column('review_run_id', sa.Integer(), sa.ForeignKey('review_runs.id'), nullable=True),
        sa.Column('payment_order_id', sa.Integer(), sa.ForeignKey('payment_orders.id'), nullable=True, unique=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
    )
    op.create_index('ix_credit_entries_account_id', 'credit_entries', ['account_id'])
    op.add_column(
        'review_runs',
        sa.Column('credits_charged', sa.Integer(), nullable=False, server_default='0'),
    )


def downgrade() -> None:
    op.drop_column('review_runs', 'credits_charged')
    op.drop_table('credit_entries')
    op.drop_table('payment_orders')
    op.drop_table('credit_accounts')
