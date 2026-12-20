"""按表拆分 Alembic 自动生成的单线迁移。"""

from alembic.operations import ops
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError, rev_id

type TableKey = tuple[str | None, str]


def _group(upgrade: ops.UpgradeOps) -> dict[TableKey, list[ops.MigrateOperation]]:
    groups: dict[TableKey, list[ops.MigrateOperation]] = {}
    previous = None

    for change in upgrade.ops:
        if not isinstance(change, (ops.CreateTableOp, ops.ModifyTableOps, ops.DropTableOp)):
            raise CommandError(f"请人工处理操作 {type(change).__name__}")

        key = (change.schema, change.table_name)

        if key in groups and key != previous:
            raise CommandError("同一张表的操作交错出现，请人工确认执行顺序")

        groups.setdefault(key, []).append(change)
        previous = key

    return groups


def _title(key: TableKey, changes: list[ops.MigrateOperation]) -> str:
    schema, table = key
    name = f"{schema}.{table}" if schema else table

    if isinstance(changes[0], ops.CreateTableOp):
        return f"create {name}"

    if isinstance(changes[-1], ops.DropTableOp):
        return f"drop {name}"

    return f"alter {name}"


def split_by_table(
    context: MigrationContext,
    _revision: object,
    directives: list[ops.MigrationScript],
) -> None:
    """仅用于自动生成版本，保留 Alembic 给出的操作顺序。"""
    if len(directives) != 1 or len(directives[0].upgrade_ops_list) != 1:
        raise CommandError("只支持单一迁移流")

    source = directives[0]
    groups = _group(source.upgrade_ops_list[0])

    # 没有结构变化时不生成空迁移文件。
    if not groups:
        directives.clear()
        return

    # 已有迁移历史时，禁止从 base 重新建立独立的版本链。
    if source.head == "base" and context.get_current_heads():
        raise CommandError("已有迁移版本，不能使用 --head base 另建版本链")

    # 单表变更直接保留原始迁移对象及命令行参数。
    if len(groups) == 1:
        key, changes = next(iter(groups.items()))
        source.message = source.message or _title(key, changes)
        return

    options = context.config.cmd_opts if context.config else None

    if source.splice or source.branch_label or source.depends_on or getattr(options, "rev_id", None):
        raise CommandError("多表拆分不支持分支、额外依赖或指定版本号")

    result: list[ops.MigrationScript] = []
    parent = source.head

    for key, changes in groups.items():
        upgrade = ops.UpgradeOps(ops=changes)
        current = rev_id()

        message = _title(key, changes)

        if source.message:
            message += f" - {source.message}"

        result.append(
            ops.MigrationScript(
                rev_id=current,
                upgrade_ops=upgrade,
                downgrade_ops=upgrade.reverse(),
                message=message,
                head=parent,
                imports=set(source.imports),
                version_path=source.version_path,
            )
        )

        # 下一个迁移版本依赖当前版本，保持单一版本链。
        parent = current

    directives[:] = result
