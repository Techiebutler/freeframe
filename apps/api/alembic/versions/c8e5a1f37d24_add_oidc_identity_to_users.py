"""OpenID Connect sign-in: which login at the provider an account is connected to

Revision ID: c8e5a1f37d24
Revises: b6f1d8a3c5e7
Create Date: 2026-12-27

Adds `users.oidc_issuer` and `users.oidc_subject` (#748), empty for every
existing account and unique together, so one login opens at most one account.

The downgrade forgets the connections. It also puts a default sign-in method of
'oidc' back to 'magic_code': an older API fails to answer `GET
/instance/branding` with a value it does not know.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'c8e5a1f37d24'
down_revision: Union[str, Sequence[str], None] = 'b6f1d8a3c5e7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('oidc_issuer', sa.String(length=255), nullable=True))
    op.add_column('users', sa.Column('oidc_subject', sa.String(length=255), nullable=True))
    op.create_unique_constraint('uq_users_oidc_identity', 'users', ['oidc_issuer', 'oidc_subject'])


def downgrade() -> None:
    op.execute("UPDATE instance_branding SET default_login_mode = 'magic_code' WHERE default_login_mode = 'oidc'")
    op.drop_constraint('uq_users_oidc_identity', 'users', type_='unique')
    op.drop_column('users', 'oidc_subject')
    op.drop_column('users', 'oidc_issuer')
