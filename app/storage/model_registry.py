"""集中加载应用 ORM 模型，向 Alembic 和数据库测试提供表结构。"""

from sqlalchemy import MetaData, Table, inspect

from app.credentials.persistence.models import Credential
from app.model_provider.persistence.models import Model, Provider
from app.storage.orm.base import Base
from app.workspace.persistence.models import Workspace, WorkspaceGroup

_ORM_MODELS: tuple[type[Base], ...] = (
    Credential,
    Provider,
    Model,
    WorkspaceGroup,
    Workspace,
)


def load_model_metadata() -> MetaData:
    """校验显式模型清单，返回应用共享的元数据，不连接数据库。"""
    if not _ORM_MODELS:
        raise RuntimeError("应用 ORM 模型清单不能为空")

    metadata = Base.metadata
    declared_keys: set[str] = set()

    for model in _ORM_MODELS:
        mapper = inspect(model, raiseerr=False)
        if mapper is None or mapper.registry is not Base.registry:
            raise RuntimeError(f"{model.__name__} 未映射到 Base.registry")

        table = mapper.local_table
        if not isinstance(table, Table) or metadata.tables.get(table.key) is not table:
            raise RuntimeError(f"{model.__name__} 对应的表未注册到 Base.metadata")

        declared_keys.add(table.key)

    # 同一模块的其他模型可能随导入一起注册，不能让它们悄悄进入迁移范围。
    unexpected = sorted(set(metadata.tables) - declared_keys)
    if unexpected:
        raise RuntimeError(f"存在未列入 ORM 模型清单的表：{', '.join(unexpected)}")

    return metadata
