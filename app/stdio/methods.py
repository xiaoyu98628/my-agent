"""集中声明 stdio 方法，并将已校验的请求绑定到业务服务。"""

import json
from collections.abc import Awaitable, Callable
from enum import StrEnum, unique

from pydantic import ValidationError

from app.credentials.service import CredentialService
from app.inference.client import ModelClient
from app.model_provider.compatibility import ParameterIssue
from app.model_provider.model_service import ModelService
from app.model_provider.provider_service import ProviderService
from app.stdio import params, responses
from app.stdio.codes import RpcCode
from app.stdio.protocol import (
    MAX_OUTPUT_BYTES,
    Handler,
    OutputLimitError,
    Request,
    Result,
    encode_notification,
)
from app.workspace.service import WorkspaceService

_TEXT_CHARS = 64 * 1024

_STREAM_BYTES = 8 * 1024 * 1024


@unique
class ControlMethod(StrEnum):
    """由连接所有者处理，不占用普通业务任务容量。"""

    CANCEL = "request.cancel"
    SHUTDOWN = "system.shutdown"


@unique
class Method(StrEnum):
    """允许客户端调用的普通 RPC 方法。"""

    INFO = "system.info"

    GROUP_CREATE = "workspace.group.create"
    GROUP_LIST = "workspace.group.list"
    GROUP_RENAME = "workspace.group.rename"
    GROUP_DELETE = "workspace.group.delete"

    WORKSPACE_CREATE = "workspace.create"
    WORKSPACE_GET = "workspace.get"
    WORKSPACE_LIST = "workspace.list"
    WORKSPACE_UPDATE = "workspace.update"
    WORKSPACE_CHANGE_STATE = "workspace.change_state"

    CREDENTIAL_CREATE = "credential.create"
    CREDENTIAL_GET = "credential.get"
    CREDENTIAL_REPLACE = "credential.replace_source"
    CREDENTIAL_DELETE = "credential.delete"

    PROVIDER_CREATE = "provider.create"
    PROVIDER_GET = "provider.get"
    PROVIDER_LIST = "provider.list"
    PROVIDER_UPDATE = "provider.update"
    PROVIDER_DELETE = "provider.delete"

    MODEL_CREATE = "model.create"
    MODEL_GET = "model.get"
    MODEL_LIST = "model.list"
    MODEL_UPDATE = "model.update"
    MODEL_ENABLE = "model.set_enabled"
    MODEL_DELETE = "model.delete"
    MODEL_CHECK = "model.check"

    INFERENCE_INVOKE = "inference.invoke"
    INFERENCE_STREAM = "inference.stream"


@unique
class Event(StrEnum):
    """由服务端主动发出的通知。"""

    INFERENCE_DELTA = "inference.delta"


def _bind[T: params.Params](
    schema: type[T],
    operation: Callable[[T], Awaitable[object]],
) -> Handler:
    """绑定管理接口，统一执行参数校验和公开快照转换。"""

    async def handle(request: Request) -> Result:
        try:
            arguments = schema.model_validate(request.params)

        except ValidationError:
            return RpcCode.INVALID_PARAMS

        payload = json.dumps(
            arguments.model_dump(
                mode="json",
                exclude_unset=True,
            ),
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        )

        # 为响应标识、版本、时间戳等元数据预留空间。
        if len(payload) > MAX_OUTPUT_BYTES - 64 * 1024:
            return RpcCode.INVALID_PARAMS

        result = await operation(arguments)

        return responses.public_result(result)

    return handle


def _workspace_methods(
    service: WorkspaceService,
) -> dict[Method, Handler]:
    return {
        Method.GROUP_CREATE: _bind(
            params.GroupCreate,
            lambda p: service.create_group(p.name),
        ),
        Method.GROUP_LIST: _bind(
            params.CursorPage,
            lambda p: service.list_groups(
                after_id=p.after_id,
                limit=p.limit,
            ),
        ),
        Method.GROUP_RENAME: _bind(
            params.GroupRename,
            lambda p: service.rename_group(
                p.id,
                name=p.name,
                expected_revision=p.expected_revision,
            ),
        ),
        Method.GROUP_DELETE: _bind(
            params.Change,
            lambda p: service.delete_group(
                p.id,
                expected_revision=p.expected_revision,
            ),
        ),
        Method.WORKSPACE_CREATE: _bind(
            params.Create[params.WorkspaceConfig],
            lambda p: service.create(
                p.config.to_input(),
            ),
        ),
        Method.WORKSPACE_GET: _bind(
            params.ById,
            lambda p: service.get(p.id),
        ),
        Method.WORKSPACE_LIST: _bind(
            params.WorkspaceList,
            lambda p: service.list_workspaces(
                view=p.view,
                group_id=p.group_id,
                ungrouped=p.ungrouped,
                offset=p.offset,
                limit=p.limit,
            ),
        ),
        Method.WORKSPACE_UPDATE: _bind(
            params.Update[params.WorkspaceConfig],
            lambda p: service.update(
                p.id,
                config=p.config.to_input(),
                expected_revision=p.expected_revision,
            ),
        ),
        Method.WORKSPACE_CHANGE_STATE: _bind(
            params.WorkspaceState,
            lambda p: service.change_state(
                p.id,
                action=p.action,
                expected_revision=p.expected_revision,
            ),
        ),
    }


def _credential_methods(
    service: CredentialService,
) -> dict[Method, Handler]:
    return {
        Method.CREDENTIAL_CREATE: _bind(
            params.CredentialCreate,
            lambda p: service.create(
                kind=p.kind,
                source=p.credential_input(),
            ),
        ),
        Method.CREDENTIAL_GET: _bind(
            params.ById,
            lambda p: service.get_info(p.id),
        ),
        Method.CREDENTIAL_REPLACE: _bind(
            params.CredentialReplace,
            lambda p: service.replace_source(
                p.id,
                expected_revision=p.expected_revision,
                source=p.credential_input(),
            ),
        ),
        Method.CREDENTIAL_DELETE: _bind(
            params.Change,
            lambda p: service.delete(
                p.id,
                expected_revision=p.expected_revision,
            ),
        ),
    }


def _provider_methods(
    service: ProviderService,
) -> dict[Method, Handler]:
    return {
        Method.PROVIDER_CREATE: _bind(
            params.Create[params.ProviderConfig],
            lambda p: service.create(
                p.config.to_input(),
            ),
        ),
        Method.PROVIDER_GET: _bind(
            params.ById,
            lambda p: service.get(p.id),
        ),
        Method.PROVIDER_LIST: _bind(
            params.CursorPage,
            lambda p: service.list_providers(
                after_id=p.after_id,
                limit=p.limit,
            ),
        ),
        Method.PROVIDER_UPDATE: _bind(
            params.Update[params.ProviderConfig],
            lambda p: service.update(
                p.id,
                config=p.config.to_input(),
                expected_revision=p.expected_revision,
            ),
        ),
        Method.PROVIDER_DELETE: _bind(
            params.Change,
            lambda p: service.delete(
                p.id,
                expected_revision=p.expected_revision,
            ),
        ),
    }


def _model_methods(
    service: ModelService,
) -> dict[Method, Handler]:
    return {
        Method.MODEL_CREATE: _bind(
            params.Create[params.ModelConfig],
            lambda p: service.create(
                p.config.to_input(),
            ),
        ),
        Method.MODEL_GET: _bind(
            params.ById,
            lambda p: service.get(p.id),
        ),
        Method.MODEL_LIST: _bind(
            params.ModelList,
            lambda p: service.list_models(
                provider_id=p.provider_id,
                selectable_only=p.selectable_only,
                after_id=p.after_id,
                limit=p.limit,
            ),
        ),
        Method.MODEL_UPDATE: _bind(
            params.Update[params.ModelConfig],
            lambda p: service.update(
                p.id,
                config=p.config.to_input(),
                expected_revision=p.expected_revision,
            ),
        ),
        Method.MODEL_ENABLE: _bind(
            params.ModelEnable,
            lambda p: service.set_enabled(
                p.id,
                enabled=p.enabled,
                expected_revision=p.expected_revision,
            ),
        ),
        Method.MODEL_DELETE: _bind(
            params.Change,
            lambda p: service.delete(
                p.id,
                expected_revision=p.expected_revision,
            ),
        ),
    }


async def _check_model(
    client: ModelClient,
    request: Request,
) -> Result:
    try:
        arguments = params.ModelCheck.model_validate(
            request.params,
        )

    except ValidationError:
        return RpcCode.INVALID_PARAMS

    issues = await client.check(
        arguments.model_id,
        overrides=arguments.overrides,
        streaming=arguments.streaming,
    )

    return {
        "unconfirmed": responses.parameter_issues(issues),
    }


async def _invoke(
    client: ModelClient,
    request: Request,
) -> Result:
    try:
        arguments = params.InferenceParams.model_validate(
            request.params,
        )

    except ValidationError:
        return RpcCode.INVALID_PARAMS

    issues: list[ParameterIssue] = []

    reply = await client.ainvoke(
        arguments.model_id,
        arguments.to_messages(),
        overrides=arguments.overrides,
        on_issues=issues.extend,
    )

    return responses.inference(reply, issues)


async def _stream(
    client: ModelClient,
    request: Request,
) -> Result:
    """执行文本流式推理，并在协议边界控制事件大小和顺序。"""
    emit = request.emit

    if emit is None:
        raise RuntimeError("流式请求缺少连接事件发送能力")

    try:
        arguments = params.InferenceParams.model_validate(
            request.params,
        )

    except ValidationError:
        return RpcCode.INVALID_PARAMS

    issues: list[ParameterIssue] = []

    sequence = 0
    remaining = _STREAM_BYTES

    async with client.stream(
        arguments.model_id,
        arguments.to_messages(),
        overrides=arguments.overrides,
        on_issues=issues.extend,
    ) as chunks:
        async for chunk in chunks:
            text = chunk.content

            if not isinstance(text, str):
                raise TypeError("流式分片必须为文本")

            usage = responses.usage(chunk)

            if not text and usage is None:
                continue

            # 按 Python 字符边界切分。
            # 只有用量而没有正文时仍然生成一次事件。
            for start in range(
                0,
                max(1, len(text)),
                _TEXT_CHARS,
            ):
                end = start + _TEXT_CHARS

                try:
                    payload = encode_notification(
                        Event.INFERENCE_DELTA,
                        {
                            "request_id": request.request_id,
                            "sequence": sequence,
                            "text": text[start:end],
                            "usage": (usage if end >= len(text) else None),
                        },
                    )

                except OutputLimitError:
                    return RpcCode.OUTPUT_LIMIT

                if len(payload) > remaining:
                    return RpcCode.OUTPUT_LIMIT

                # 收到写入确认后才继续消费模型输出。
                await emit(payload)

                remaining -= len(payload)
                sequence += 1

    return {
        "event_count": sequence,
        "unconfirmed": responses.parameter_issues(
            issues,
        ),
    }


def _inference_methods(
    client: ModelClient,
) -> dict[Method, Handler]:
    return {
        Method.MODEL_CHECK: lambda request: _check_model(
            client,
            request,
        ),
        Method.INFERENCE_INVOKE: lambda request: _invoke(
            client,
            request,
        ),
        Method.INFERENCE_STREAM: lambda request: _stream(
            client,
            request,
        ),
    }


def build_methods(
    *,
    workspaces: WorkspaceService,
    credentials: CredentialService,
    providers: ProviderService,
    models: ModelService,
    inference: ModelClient,
) -> dict[Method, Handler]:
    """装配普通业务方法，校验重复注册和遗漏注册。"""
    handlers: dict[Method, Handler] = {}

    groups = (
        _workspace_methods(workspaces),
        _credential_methods(credentials),
        _provider_methods(providers),
        _model_methods(models),
        _inference_methods(inference),
    )

    for group in groups:
        if handlers.keys() & group.keys():
            raise RuntimeError("检测到重复注册的 RPC 方法")

        handlers.update(group)

    expected = set(Method) - {Method.INFO}

    if set(handlers) != expected:
        raise RuntimeError("RPC 方法声明和实现不一致")

    return handlers
