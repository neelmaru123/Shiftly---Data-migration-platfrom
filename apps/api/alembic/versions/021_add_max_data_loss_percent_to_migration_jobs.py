"""add_max_data_loss_percent_to_migration_jobs

Revision ID: f9a0b1c2d3e4
Revises: e8f9a0b1c2d3
Create Date: 2026-11-03 14:45:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'f9a0b1c2d3e4'
down_revision: Union[str, None] = 'e8f9a0b1c2d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'migration_jobs',
        sa.Column(
            'max_data_loss_percent',
            sa.Float(),
            nullable=False,
            server_default='50.0',
            comment="Maximum allowed data loss threshold percentage before auto-aborting.",
        ),
    )


def downgrade() -> None:
    op.drop_column('migration_jobs', 'max_data_loss_percent')

