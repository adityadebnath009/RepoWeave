from typing import Any

from repoweave.repositories.in_memory import InMemoryConversationRepository
from repoweave.repositories.interfaces import (
    ConversationRepository,
    MemoryRepository,
    ProjectRepository,
    UserRepository,
)

__all__ = [
    "ConversationRepository",
    "InMemoryConversationRepository",
    "MemoryRepository",
    "PostgresConversationRepository",
    "PostgresMemoryRepository",
    "PostgresProjectRepository",
    "PostgresUserRepository",
    "ProjectRepository",
    "UserRepository",
]

_POSTGRES_EXPORTS = {
    "PostgresConversationRepository": "repoweave.repositories.postgres_conversation",
    "PostgresMemoryRepository": "repoweave.repositories.postgres_memory",
    "PostgresProjectRepository": "repoweave.repositories.postgres_project",
    "PostgresUserRepository": "repoweave.repositories.postgres_user",
}


def __getattr__(name: str) -> Any:
    """Lazily import Postgres repositories so CLI users don't need psycopg installed."""
    module_path = _POSTGRES_EXPORTS.get(name)
    if module_path is not None:
        from importlib import import_module

        module = import_module(module_path)
        return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")