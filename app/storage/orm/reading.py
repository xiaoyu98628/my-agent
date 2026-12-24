"""统一处理 ORM 读取和解码数据库记录时的异常。"""

from collections.abc import Generator
from contextlib import contextmanager

from app.storage.codes import DatabaseCode
from app.storage.errors import DatabaseOperationError


@contextmanager
def reading_rows(entity: str) -> Generator[None]:
    """只包围执行和取行，不包围业务校验、事务管理或外部 I/O。"""
    try:
        yield

    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise DatabaseOperationError(
            DatabaseCode.OPERATION_FAILED,
            detail=f"{entity}存储数据无效",
        ) from exc
