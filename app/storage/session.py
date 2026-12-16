"""创建异步 Session 工厂，统一事务和会话生命周期规则。"""

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """为指定引擎创建工厂，由调用方显式划定每次操作的事务范围。"""
    return async_sessionmaker(
        bind=engine,
        expire_on_commit=False,
        autobegin=False,
        close_resets_only=False,
    )
