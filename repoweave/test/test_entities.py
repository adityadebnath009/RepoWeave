from sqlalchemy.orm import configure_mappers

from repoweave.entities.base import Base
from repoweave.entities.user import User
from repoweave.entities.conversation import Conversation
from repoweave.entities.message import Message

configure_mappers()

print("Registered tables:", list(Base.metadata.tables.keys()))
print("All entity mappings configured successfully.")
