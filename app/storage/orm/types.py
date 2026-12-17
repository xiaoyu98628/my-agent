"""统一数据库时间点的写入和读取规则。"""

from datetime import UTC, datetime

from sqlalchemy import DateTime
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator[datetime]):
    """只接受带时区的时间点，查询结果统一返回 UTC 时间。"""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(
        self,
        value: datetime | None,
        dialect: Dialect,
    ) -> datetime | None:
        """写入前转换到 UTC，SQLite 使用不带时区的 UTC 值。"""
        if value is None:
            return None

        if not isinstance(value, datetime):
            raise TypeError("时间字段必须是 datetime 对象")

        if value.utcoffset() is None:
            raise ValueError("时间字段必须包含时区信息")

        utc_value = value.astimezone(UTC)

        if dialect.name == "sqlite":
            return utc_value.replace(tzinfo=None)

        return utc_value

    def process_result_value(
        self,
        value: datetime | None,
        dialect: Dialect,
    ) -> datetime | None:
        """按存储约定恢复 SQLite 时间，拒绝其他后端意外返回的无时区值。"""
        if value is None:
            return None

        if value.utcoffset() is None:
            if dialect.name != "sqlite":
                raise ValueError("数据库返回了缺少时区信息的时间")

            return value.replace(tzinfo=UTC)

        return value.astimezone(UTC)
