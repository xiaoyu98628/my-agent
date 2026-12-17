"""定义应用数据库的 ORM 声明基类和约束命名规则。"""

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """让应用的 ORM 模型共享同一份表结构定义。"""

    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s_%(referred_column_0_N_name)s",
            # 检查条件可能是任意 SQL 表达式，声明时需要提供有意义的短名称。
            "ck": "ck_%(table_name)s_%(constraint_name)s",
        }
    )
