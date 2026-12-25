"""将允许公开的业务快照转换为 JSON-RPC 响应数据。"""

from langchain_core.messages import AIMessage
from pydantic import TypeAdapter

from app.credentials.types import CredentialInfo
from app.model_provider.compatibility import ParameterIssue
from app.model_provider.model_types import ModelInfo, ModelPage
from app.model_provider.provider_types import ProviderInfo, ProviderPage
from app.workspace.types import GroupInfo, WorkspaceInfo, WorkspacePage

type PublicSnapshot = (
    GroupInfo
    | WorkspaceInfo
    | WorkspacePage
    | ProviderInfo
    | ProviderPage
    | ModelInfo
    | ModelPage
)

_SNAPSHOT = TypeAdapter(PublicSnapshot)

_GROUPS = TypeAdapter(tuple[GroupInfo, ...])


def snapshot(
    value: PublicSnapshot,
) -> dict[str, object]:
    """序列化明确允许公开的配置和分页快照。"""
    result = _SNAPSHOT.dump_python(
        value,
        mode="json",
        exclude_unset=True,
        warnings="error",
    )

    if not isinstance(result, dict):
        raise TypeError("业务快照必须序列化为对象")

    return result


def groups(
    items: tuple[GroupInfo, ...],
) -> dict[str, object]:
    """返回分组列表，下一页使用本页最后一项的 ID。"""
    return {
        "items": _GROUPS.dump_python(
            items,
            mode="json",
            warnings="error",
        ),
    }


def credential(
    info: CredentialInfo,
) -> dict[str, object]:
    """只返回凭据公开元信息，隐藏主密钥标识及密文格式。"""
    return {
        "id": str(info.id),
        "kind": info.kind,
        "source": info.source,
        "env_name": info.env_name,
        "created_at": info.created_at.isoformat(),
        "updated_at": info.updated_at.isoformat(),
        "revision": info.revision,
    }


def parameter_issues(
    issues: tuple[ParameterIssue, ...] | list[ParameterIssue],
) -> list[dict[str, object]]:
    """序列化参数名称、问题类型和可选范围，不包含参数原值。"""
    result: list[dict[str, object]] = []

    for issue in issues:
        item: dict[str, object] = {
            "field": issue.field,
            "code": issue.code,
        }

        if issue.limit is not None:
            item["limit"] = issue.limit

        result.append(item)

    return result


def usage(
    message: AIMessage,
) -> dict[str, int] | None:
    """保留 SDK 提供的汇总字段，不转发任意供应商元数据。"""
    value = message.usage_metadata

    if value is None:
        return None

    return {
        "input_tokens": value["input_tokens"],
        "output_tokens": value["output_tokens"],
        "total_tokens": value["total_tokens"],
    }


def inference(
    message: AIMessage,
    issues: list[ParameterIssue],
) -> dict[str, object]:
    """生成非流式文本响应，不暴露底层 SDK 对象。"""
    if not isinstance(message.content, str):
        raise TypeError("推理结果必须为文本")

    return {
        "message": {
            "role": "assistant",
            "content": message.content,
        },
        "usage": usage(message),
        "unconfirmed": parameter_issues(issues),
    }


def public_result(
    value: object,
) -> dict[str, object]:
    """转换已注册业务处理器的返回值，拒绝未声明的对象类型。"""
    if value is None:
        return {}

    if isinstance(value, CredentialInfo):
        return credential(value)

    if isinstance(
        value,
        GroupInfo
        | WorkspaceInfo
        | WorkspacePage
        | ProviderInfo
        | ProviderPage
        | ModelInfo
        | ModelPage,
    ):
        return snapshot(value)

    if isinstance(value, tuple) and all(
        isinstance(item, GroupInfo)
        for item in value
    ):
        return groups(value)

    raise TypeError("当前业务返回类型没有公开协议映射")
