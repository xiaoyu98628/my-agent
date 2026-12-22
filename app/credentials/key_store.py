"""按本地数据目录管理当前主密钥，按密文记录的标识读取已有主密钥。"""

import asyncio
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from secrets import compare_digest, token_bytes
from tempfile import TemporaryDirectory
from typing import Protocol

from filelock import FileLock, Timeout
from keyring.errors import KeyringLocked

from app.credentials.codes import CredentialCode
from app.credentials.errors import (
    CredentialKeyInvalidError,
    CredentialKeyNotFoundError,
    CredentialKeyringError,
    CredentialValidationError,
)

_KEY_BYTES = 32
_HEX = re.compile(r"[0-9a-f]{64}")
_ACCOUNT = "master"


class _Keyring(Protocol):
    def get_password(
        self,
        service: str,
        username: str,
        /,
    ) -> str | None: ...

    def set_password(
        self,
        service: str,
        username: str,
        password: str,
        /,
    ) -> None: ...


def _system_keyring() -> _Keyring:
    # 只加载明确支持的系统后端，避免自动选择第三方存储。
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring as MacKeyring

        return MacKeyring()

    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring

        return WinVaultKeyring()

    if sys.platform == "linux":
        from keyring.backends.SecretService import Keyring as LinuxKeyring

        return LinuxKeyring()

    raise CredentialKeyringError(
        CredentialCode.KEYRING_UNSUPPORTED
    )


def _call[T](operation: Callable[[], T]) -> T:
    # 限定在第三方调用边界，隐藏可能含敏感参数的原始异常文本。
    try:
        return operation()

    except CredentialKeyringError, MemoryError:
        raise

    except KeyringLocked:
        raise CredentialKeyringError(
            CredentialCode.KEYRING_LOCKED
        ) from None

    except Exception:
        raise CredentialKeyringError(
            CredentialCode.KEYRING_FAILED
        ) from None


@dataclass(frozen=True, slots=True)
class MasterKey:
    """供加解密组件短期使用的主密钥，禁止序列化或记录原始内容。"""

    material: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.material, bytes)
            or len(self.material) != _KEY_BYTES
        ):
            raise CredentialKeyInvalidError(
                CredentialCode.KEY_INVALID
            )

    @property
    def key_id(self) -> str:
        """返回随机主密钥的公开指纹，供密文记录使用。"""
        return sha256(self.material).hexdigest()


def _service(key_id: str) -> str:
    if not isinstance(key_id, str) or not _HEX.fullmatch(key_id):
        raise CredentialKeyInvalidError(
            CredentialCode.KEY_ID_INVALID
        )

    return f"my-agent.credentials.v1.{key_id}"


def _read_id(path: Path) -> str | None:
    if path.is_symlink():
        raise CredentialKeyInvalidError(
            CredentialCode.INDEX_SYMLINK
        )

    try:
        with path.open("rb") as stream:
            # 多读一个字节，拒绝截断、尾随换行或额外内容。
            raw = stream.read(65)
    except FileNotFoundError:
        return None

    if not raw.isascii():
        raise CredentialKeyInvalidError(
            CredentialCode.INDEX_INVALID
        )

    key_id = raw.decode("ascii")

    if not _HEX.fullmatch(key_id):
        raise CredentialKeyInvalidError(
            CredentialCode.INDEX_INVALID
        )

    return key_id


def _publish_id(path: Path, key_id: str) -> None:
    # 两种索引都只写公开标识。
    # 先写完整文件，再以硬链接发布，拒绝覆盖已有路径。
    with TemporaryDirectory(dir=path.parent) as directory:
        temporary = Path(directory) / path.name

        with temporary.open("xb") as stream:
            stream.write(key_id.encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())

        path.hardlink_to(temporary)


class SystemKeyStore:
    """在当前系统用户的密钥库中保存主密钥，不缓存密钥明文。"""

    def __init__(
        self,
        data_dir: Path,
        *,
        backend_factory: Callable[[], _Keyring] = _system_keyring,
    ) -> None:
        if not data_dir.is_absolute():
            raise CredentialValidationError(
                CredentialCode.DATA_DIR_INVALID
            )

        self._index = data_dir / "credential-key-id"

        self._pending = data_dir / "credential-key-id.pending"

        self._backend_factory = backend_factory

    async def for_encryption(self) -> MasterKey:
        """获取当前主密钥，必要时恢复或开始初始化。"""
        return await asyncio.to_thread(self._current)

    async def for_decryption(self, key_id: str) -> MasterKey:
        """只读取密文指定的主密钥，不创建密钥或更改本地索引。"""
        return await asyncio.to_thread(
            self._existing,
            key_id,
        )

    def _existing(self, key_id: str) -> MasterKey:
        service = _service(key_id)

        backend = _call(self._backend_factory)

        value = _call(
            lambda: backend.get_password(service, _ACCOUNT)
        )

        if value is None:
            raise CredentialKeyNotFoundError(
                CredentialCode.KEY_MISSING
            )

        if not isinstance(value, str) or not _HEX.fullmatch(value):
            raise CredentialKeyInvalidError(
                CredentialCode.KEY_FORMAT
            )

        key = MasterKey(bytes.fromhex(value))

        if not compare_digest(key.key_id, key_id):
            raise CredentialKeyInvalidError(
                CredentialCode.KEY_MISMATCH
            )

        return key

    def _current(self) -> MasterKey:
        try:
            self._index.parent.mkdir(
                parents=True,
                exist_ok=True,
            )

            # 协程取消时，工作线程仍持锁直到本次文件和密钥库操作结束。
            with FileLock(f"{self._index}.lock", timeout=10):
                return self._current_locked()

        except Timeout as exc:
            raise CredentialKeyringError(
                CredentialCode.INDEX_TIMEOUT
            ) from exc

        except PermissionError as exc:
            raise CredentialKeyringError(
                CredentialCode.INDEX_PERMISSION
            ) from exc

        except OSError as exc:
            raise CredentialKeyringError(
                CredentialCode.INDEX_IO
            ) from exc

    def _current_locked(self) -> MasterKey:
        current = _read_id(self._index)
        pending = _read_id(self._pending)

        if current is not None:
            if pending is not None and pending != current:
                raise CredentialKeyInvalidError(
                    CredentialCode.INDEX_CONFLICT
                )

            # 正式索引可能已经用于加密，主密钥缺失时必须报错。
            key = self._existing(current)

            if pending is not None:
                self._pending.unlink(missing_ok=True)

            return key

        key = self._resume_or_create(pending)

        _publish_id(self._index, key.key_id)

        self._pending.unlink(missing_ok=True)

        return key

    def _resume_or_create(self, pending: str | None) -> MasterKey:
        if pending is not None:
            try:
                return self._existing(pending)
            except CredentialKeyNotFoundError:
                # 只有尚未发布且密钥库确实没有此条目时，
                # 才允许重新开始。
                self._pending.unlink()

        backend = _call(self._backend_factory)

        try:
            key = MasterKey(token_bytes(_KEY_BYTES))
        except OSError:
            raise CredentialKeyringError(
                CredentialCode.KEY_GENERATION
            ) from None

        service = _service(key.key_id)

        if _call(
            lambda: backend.get_password(service, _ACCOUNT)
        ) is not None:
            raise CredentialKeyInvalidError(
                CredentialCode.KEY_OCCUPIED
            )

        # 写入可能实际成功后才报错，必须先留下可用于重试的标识。
        _publish_id(self._pending, key.key_id)

        _call(
            lambda: backend.set_password(
                service,
                _ACCOUNT,
                key.material.hex(),
            )
        )

        stored = _call(
            lambda: backend.get_password(service, _ACCOUNT)
        )

        if (
            not isinstance(stored, str)
            or not stored.isascii()
            or not compare_digest(stored, key.material.hex())
        ):
            raise CredentialKeyInvalidError(
                CredentialCode.KEY_VERIFY
            )

        return key
