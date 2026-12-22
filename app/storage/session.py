"""创建异步 Session 工厂，统一事务和会话生命周期规则。"""

from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker


def create_session_factory(
    engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    """为指定引擎创建工厂，由调用方显式划定每次操作的事务范围。"""
    return async_sessionmaker(
        bind=engine,
        expire_on_commit=False,
        autobegin=False,
        close_resets_only=False,
    )


@asynccontextmanager
async def preserve_primary_error[T](
    scope: AbstractAsyncContextManager[T],
) -> AsyncGenerator[T]:
    """保留作用域内的原始异常，正常退出时的清理失败仍由调用方处理。"""
    primary: BaseException | None = None

    try:
        async with scope as resource:
            try:
                yield resource

            except BaseException as exc:
                primary = exc
                raise

    except Exception as cleanup:
        if primary is None or cleanup is primary:
            raise

        primary.add_note(
            f"数据库资源清理失败（{type(cleanup).__name__}）",
        )

    else:
        return

    # 在 except 外恢复原异常，避免把清理错误挂到原始异常链上。
    raise primary
