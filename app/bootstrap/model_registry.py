"""集中加载应用 ORM 模型，向 Alembic 和数据库测试提供表结构。"""

from sqlalchemy import MetaData

from app.conversation.persistence.models import (
    Conversation,
    ConversationContextCompaction,
    ConversationEntry,
    ConversationRun,
    ConversationRunAttempt,
    ConversationRunStep,
    ConversationThread,
)
from app.credentials.persistence.models import Credential
from app.files.persistence.models import File, FileObject, FileStoreMetadata
from app.model_provider.persistence.models import Model, Provider
from app.storage.metadata import validate_model_metadata
from app.storage.orm.base import Base
from app.workspace.persistence.models import Workspace, WorkspaceGroup

_ORM_MODELS: tuple[type[Base], ...] = (
    Credential,
    File,
    FileObject,
    FileStoreMetadata,
    Provider,
    Model,
    WorkspaceGroup,
    Workspace,
    Conversation,
    ConversationThread,
    ConversationRun,
    ConversationRunAttempt,
    ConversationRunStep,
    ConversationEntry,
    ConversationContextCompaction,
)


def load_model_metadata() -> MetaData:
    """返回应用启动和 Alembic 共用的元数据。"""
    return validate_model_metadata(_ORM_MODELS)
