"""按本地数据目录管理当前主密钥，按密文记录的标识读取已有主密钥。"""

import asyncio
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from secrets import compare_digest, token_bytes
from tempfile import TemporaryDirectory
from typing import Protocol

from filelock import FileLock

from app.credentials.errors import CredentialKeyInvalidError, CredentialKeyNotFoundError, CredentialKeyringError

_KEY_BYTES = 32
_HEX = re.compile(r"[0-9a-f]{64}")
_ACCOUNT = "master"


class _Keyring(Protocol):
    def get_password(self, service: str, username: str, /) -> str | None: ...

    def set_password(self, service: str, username: str, password: str, /) -> None: ...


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

    raise CredentialKeyringError("当前平台没有受支持的系统密钥库")


def _call[T](operation: Callable[[], T]) -> T:
    # 限定在第三方调用边界，隐藏可能含敏感参数的原始异常文本。
    try:
        return operation()
    except CredentialKeyringError, MemoryError:
        raise
    except Exception:
        raise CredentialKeyringError("系统密钥库操作失败") from None


@dataclass(frozen=True, slots=True)
class MasterKey:
    """供加解密组件短期使用的主密钥，禁止序列化或记录原始内容。"""

    material: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.material, bytes) or len(self.material) != _KEY_BYTES:
            raise CredentialKeyInvalidError("主密钥长度或类型无效")

    @property
    def key_id(self) -> str:
        """返回随机主密钥的公开指纹，供密文记录使用。"""
        return sha256(self.material).hexdigest()


def _service(key_id: str) -> str:
    if not isinstance(key_id, str) or not _HEX.fullmatch(key_id):
        raise CredentialKeyInvalidError("主密钥标识无效")
    return f"my-agent.credentials.v1.{key_id}"


class SystemKeyStore:
    """在当前系统用户的密钥库中保存主密钥，不缓存密钥明文。"""

    def __init__(self, data_dir: Path, *, backend_factory: Callable[[], _Keyring] = _system_keyring) -> None:
        if not data_dir.is_absolute():
            raise ValueError("应用数据目录必须是绝对路径")
        self._index = data_dir / "credential-key-id"
        self._backend_factory = backend_factory

    async def for_encryption(self) -> MasterKey:
        """获取当前主密钥，只有本地索引不存在时才初始化。"""
        return await asyncio.to_thread(self._current)

    async def for_decryption(self, key_id: str) -> MasterKey:
        """只读取密文指定的主密钥，不创建密钥或更改本地索引。"""
        return await asyncio.to_thread(self._existing, key_id)

    def _existing(self, key_id: str) -> MasterKey:
        service = _service(key_id)
        backend = _call(self._backend_factory)
        value = _call(lambda: backend.get_password(service, _ACCOUNT))
        if value is None:
            raise CredentialKeyNotFoundError("找不到指定的主密钥")
        if not isinstance(value, str) or not _HEX.fullmatch(value):
            raise CredentialKeyInvalidError("系统密钥库中的主密钥格式无效")

        key = MasterKey(bytes.fromhex(value))
        if not compare_digest(key.key_id, key_id):
            raise CredentialKeyInvalidError("主密钥与标识不匹配")
        return key

    def _current(self) -> MasterKey:
        path = self._index
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # 在线程内持有跨进程锁，协程取消也不会让进行中的写入提前解锁。
            with FileLock(f"{path}.lock", timeout=10):
                if path.is_symlink():
                    raise CredentialKeyInvalidError("主密钥索引不能是符号链接")
                try:
                    with path.open("rb") as stream:
                        # 多读一个字节，拒绝带有额外内容的索引。
                        raw = stream.read(65)
                except FileNotFoundError:
                    return self._create()

                if not raw.isascii():
                    raise CredentialKeyInvalidError("主密钥索引无效")
                return self._existing(raw.decode("ascii"))
        except OSError as exc:
            raise CredentialKeyringError("无法访问或锁定主密钥索引") from exc

    def _create(self) -> MasterKey:
        backend = _call(self._backend_factory)
        key = MasterKey(token_bytes(_KEY_BYTES))
        service = _service(key.key_id)
        if _call(lambda: backend.get_password(service, _ACCOUNT)) is not None:
            raise CredentialKeyInvalidError("主密钥标识已被占用")

        _call(lambda: backend.set_password(service, _ACCOUNT, key.material.hex()))
        stored = _call(lambda: backend.get_password(service, _ACCOUNT))
        if not isinstance(stored, str) or not stored.isascii() or not compare_digest(stored, key.material.hex()):
            raise CredentialKeyInvalidError("主密钥写入校验失败")

        # 与配置初始化相同，回读成功后才发布索引，避免覆盖并发创建的文件。
        with TemporaryDirectory(dir=self._index.parent) as directory:
            temporary = Path(directory) / self._index.name
            temporary.write_bytes(key.key_id.encode("ascii"))
            self._index.hardlink_to(temporary)
        return key
