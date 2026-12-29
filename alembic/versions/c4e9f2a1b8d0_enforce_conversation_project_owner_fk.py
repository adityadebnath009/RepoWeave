"""enforce conversation project ownership via composite foreign key

Revision ID: c4e9f2a1b8d0
Revises: 7a48cdda872d
Create Date: 2026-12-29 14:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "c4e9f2a1b8d0"
down_revision: Union[str, Sequence[str], None] = "7a48cdda872d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_unique_constraint(
        "uq_project_id_user_id",
        "projects",
        ["id", "user_id"],
    )
    op.drop_constraint(
        "fk_conversations_project_id_projects",
        "conversations",
        type_="foreignkey",
    )
    op.execute(
        """
        ALTER TABLE conversations
        ADD CONSTRAINT fk_conversations_project_id_user_id_projects
        FOREIGN KEY (project_id, user_id)
        REFERENCES projects (id, user_id)
        ON DELETE SET NULL (project_id)
        """
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(
        "fk_conversations_project_id_user_id_projects",
        "conversations",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_conversations_project_id_projects",
        "conversations",
        "projects",
        ["project_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.drop_constraint(
        "uq_project_id_user_id",
        "projects",
        type_="unique",
    )
