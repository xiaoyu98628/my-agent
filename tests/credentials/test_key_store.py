"""通过内存密钥库和临时数据目录验证主密钥的初始化、读取、故障保护和并发行为。"""

import asyncio
import os
from hashlib import sha256
from pathlib import Path
from threading import Event
from traceback import format_exception
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from filelock import FileLock, Timeout
from keyring.errors import InitError, KeyringLocked, PasswordSetError

from app.credentials import key_store
from app.credentials.codes import CredentialCode
from app.credentials.errors import (
    CredentialKeyInvalidError,
    CredentialKeyNotFoundError,
    CredentialKeyringError,
    CredentialValidationError,
)
from app.credentials.key_store import MasterKey, SystemKeyStore
from tests.credentials.memory_keyring import MemoryKeyring

_INDEX = "credential-key-id"
_MATERIAL = bytes(range(32))
_KEY_ID = sha256(_MATERIAL).hexdigest()
_ENTRY = (f"my-agent.credentials.v1.{_KEY_ID}", "master")


def test_master_key_contract() -> None:
    key = MasterKey(_MATERIAL)
    assert key.key_id == _KEY_ID
    assert repr(_MATERIAL) not in repr(key)
    assert "material=" not in repr(key)
    for size in (0, 31, 33):
        with pytest.raises(CredentialKeyInvalidError) as caught:
            MasterKey(bytes(size))
        assert caught.value.error is CredentialCode.KEY_INVALID
    with pytest.raises(CredentialValidationError) as invalid:
        SystemKeyStore(Path("relative"))
    assert invalid.value.error is CredentialCode.DATA_DIR_INVALID


def test_lazy_creation_and_reopen(tmp_path: Path, backend: MemoryKeyring) -> None:
    directory = tmp_path / "profile"
    factory = Mock(return_value=backend)
    store = SystemKeyStore(directory, backend_factory=factory)
    assert not directory.exists()
    factory.assert_not_called()

    with patch.object(key_store, "token_bytes", return_value=_MATERIAL) as generate:
        key = asyncio.run(store.for_encryption())
    generate.assert_called_once_with(32)
    assert key.material == _MATERIAL
    assert backend.entries == {_ENTRY: _MATERIAL.hex()}
    if os.name == "posix":
        assert directory.stat().st_mode & 0o077 == 0
    assert (directory / _INDEX).read_bytes() == _KEY_ID.encode("ascii")

    reopened = SystemKeyStore(directory, backend_factory=factory)
    assert asyncio.run(reopened.for_encryption()) == key
    assert asyncio.run(reopened.for_decryption(_KEY_ID)) == key
    assert backend.writes == 1


def test_profiles_and_historical_keys(tmp_path: Path, backend: MemoryKeyring, store: SystemKeyStore) -> None:
    other = SystemKeyStore(tmp_path / "other", backend_factory=lambda: backend)
    old = asyncio.run(store.for_encryption())
    assert asyncio.run(other.for_encryption()) != old

    # 丢失当前索引不影响按密文中的标识读取，读取也不能重新发布索引。
    index = tmp_path / _INDEX
    index.unlink()
    assert asyncio.run(store.for_decryption(old.key_id)) == old
    assert not index.exists()
    current = asyncio.run(store.for_encryption())
    assert current != old
    assert asyncio.run(store.for_decryption(old.key_id)) == old
    assert asyncio.run(store.for_encryption()) == current
    assert backend.writes == 3


def test_missing_key_never_replaced(tmp_path: Path, backend: MemoryKeyring, store: SystemKeyStore) -> None:
    with pytest.raises(CredentialKeyNotFoundError) as failure:
        asyncio.run(store.for_decryption(_KEY_ID))
    assert failure.value.error is CredentialCode.KEY_MISSING
    assert not list(tmp_path.iterdir())

    key = asyncio.run(store.for_encryption())
    backend.entries.clear()
    with pytest.raises(CredentialKeyNotFoundError):
        asyncio.run(store.for_encryption())
    with pytest.raises(CredentialKeyNotFoundError):
        asyncio.run(store.for_decryption(key.key_id))
    assert (tmp_path / _INDEX).read_text() == key.key_id
    assert not backend.entries
    assert backend.writes == 1


@pytest.mark.parametrize("value", ["", "a" * 63, "a" * 65, "A" * 64, "g" * 64, _KEY_ID + "\n", "密钥"])
def test_invalid_id_never_reaches_keyring(tmp_path: Path, value: str) -> None:
    factory = Mock()
    store = SystemKeyStore(tmp_path, backend_factory=factory)
    with pytest.raises(CredentialKeyInvalidError) as failure:
        asyncio.run(store.for_decryption(value))
    assert failure.value.error is CredentialCode.KEY_ID_INVALID

    index = tmp_path / _INDEX
    index.write_bytes(value.encode())
    with pytest.raises(CredentialKeyInvalidError) as failure:
        asyncio.run(store.for_encryption())
    assert failure.value.error is CredentialCode.INDEX_INVALID
    assert index.read_bytes() == value.encode()
    factory.assert_not_called()


def test_dangling_symlink_does_not_trigger_creation(
    tmp_path: Path, backend: MemoryKeyring, store: SystemKeyStore
) -> None:
    index = tmp_path / _INDEX
    target = tmp_path / "missing"
    try:
        index.symlink_to(target)
    except (NotImplementedError, PermissionError) as exc:
        pytest.skip(f"当前环境无法创建文件符号链接：{exc}")
    with pytest.raises(CredentialKeyInvalidError) as failure:
        asyncio.run(store.for_encryption())
    assert failure.value.error is CredentialCode.INDEX_SYMLINK
    assert index.is_symlink() and not target.exists()
    assert backend.writes == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["", "invalid", "AA" * 32, "00" * 32])
async def test_corrupt_or_mismatched_key(store: SystemKeyStore, backend: MemoryKeyring, value: str) -> None:
    backend.entries[_ENTRY] = value
    with pytest.raises(CredentialKeyInvalidError) as failure:
        await store.for_decryption(_KEY_ID)
    expected = CredentialCode.KEY_MISMATCH if value == "00" * 32 else CredentialCode.KEY_FORMAT
    assert failure.value.error is expected
    assert backend.entries == {_ENTRY: value}
    assert backend.writes == 0


def test_existing_entry_never_overwritten(tmp_path: Path, store: SystemKeyStore, backend: MemoryKeyring) -> None:
    backend.entries[_ENTRY] = "occupied"
    with (
        patch.object(key_store, "token_bytes", return_value=_MATERIAL),
        pytest.raises(CredentialKeyInvalidError) as failure,
    ):
        asyncio.run(store.for_encryption())
    assert failure.value.error is CredentialCode.KEY_OCCUPIED
    assert backend.entries == {_ENTRY: "occupied"}
    assert backend.writes == 0
    assert not (tmp_path / _INDEX).exists()
    assert not (tmp_path / f"{_INDEX}.pending").exists()


@pytest.mark.parametrize("stored", [None, "00" * 32, "无效"])
def test_failed_readback_never_publishes_index(
    tmp_path: Path, store: SystemKeyStore, backend: MemoryKeyring, stored: str | None
) -> None:
    with (
        patch.object(backend, "get_password", side_effect=[None, stored]),
        pytest.raises(CredentialKeyInvalidError) as failure,
    ):
        asyncio.run(store.for_encryption())
    assert failure.value.error is CredentialCode.KEY_VERIFY
    assert backend.writes == 1
    assert not (tmp_path / _INDEX).exists()


@pytest.mark.parametrize("stage", ["init", "read", "write", "verify"])
def test_keyring_failure_is_sanitized_and_retryable(tmp_path: Path, stage: str) -> None:
    marker = "private-backend-marker"
    backend = Mock(spec=MemoryKeyring)
    backend.get_password.return_value = None
    factory = Mock(return_value=backend)
    if stage == "init":
        factory.side_effect = InitError(marker)
    elif stage == "read":
        backend.get_password.side_effect = KeyringLocked(marker)
    elif stage == "write":
        backend.set_password.side_effect = PasswordSetError(marker)
    else:
        backend.get_password.side_effect = [None, OSError(marker)]

    store = SystemKeyStore(tmp_path, backend_factory=factory)
    with pytest.raises(CredentialKeyringError) as caught:
        asyncio.run(store.for_encryption())
    assert caught.value.error is (CredentialCode.KEYRING_LOCKED if stage == "read" else CredentialCode.KEYRING_FAILED)
    assert marker not in "".join(format_exception(caught.value))
    assert not (tmp_path / _INDEX).exists()
    if stage in ("init", "read"):
        backend.set_password.assert_not_called()

    factory.side_effect = None
    factory.return_value = MemoryKeyring()
    key = asyncio.run(store.for_encryption())
    assert asyncio.run(store.for_decryption(key.key_id)) == key


def test_lock_timeout_never_reaches_keyring(tmp_path: Path) -> None:
    factory = Mock()
    store = SystemKeyStore(tmp_path, backend_factory=factory)
    lock_path = tmp_path / f"{_INDEX}.lock"
    # 真正占用索引锁，只将等待方的超时缩短到零。
    with (
        FileLock(lock_path, timeout=1),
        patch.object(key_store, "FileLock", return_value=FileLock(lock_path, timeout=0)),
        pytest.raises(CredentialKeyringError) as caught,
    ):
        asyncio.run(store.for_encryption())
    assert caught.value.error is CredentialCode.INDEX_TIMEOUT
    assert isinstance(caught.value.__cause__, Timeout)
    factory.assert_not_called()
    assert not (tmp_path / _INDEX).exists()


def test_index_publication_preserves_concurrent_file(
    tmp_path: Path, backend: MemoryKeyring, store: SystemKeyStore
) -> None:
    index = tmp_path / _INDEX

    def publish_first(service: str, username: str, password: str) -> None:
        backend.entries[service, username] = password
        index.write_text(_KEY_ID)

    with (
        patch.object(backend, "set_password", side_effect=publish_first),
        pytest.raises(CredentialKeyringError) as caught,
    ):
        asyncio.run(store.for_encryption())
    assert caught.value.error is CredentialCode.INDEX_IO
    assert isinstance(caught.value.__cause__, FileExistsError)
    assert index.read_text() == _KEY_ID


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "backend_name"), [("darwin", "mac"), ("win32", "windows"), ("linux", "linux")])
async def test_platform_backend_selection(tmp_path: Path, platform: str, backend_name: str) -> None:
    # 全部替换后再走默认装配路径，防止分支选错时触及真实系统密钥库。
    with (
        patch.object(key_store, "sys", SimpleNamespace(platform=platform)),
        patch("keyring.backends.macOS.Keyring") as mac,
        patch("keyring.backends.Windows.WinVaultKeyring") as windows,
        patch("keyring.backends.SecretService.Keyring") as linux,
    ):
        selected = {"mac": mac, "windows": windows, "linux": linux}[backend_name]
        selected.return_value.get_password.return_value = _MATERIAL.hex()
        key = await SystemKeyStore(tmp_path).for_decryption(_KEY_ID)
        assert key.material == _MATERIAL
        selected.return_value.get_password.assert_called_once_with(*_ENTRY)
        selected.return_value.set_password.assert_not_called()


def test_unsupported_platform_does_not_fall_back(tmp_path: Path) -> None:
    with (
        patch.object(key_store, "sys", SimpleNamespace(platform="unsupported")),
        patch("keyring.get_keyring") as auto_select,
        pytest.raises(CredentialKeyringError) as failure,
    ):
        asyncio.run(SystemKeyStore(tmp_path).for_encryption())
    assert failure.value.error is CredentialCode.KEYRING_UNSUPPORTED
    auto_select.assert_not_called()
    assert not (tmp_path / _INDEX).exists()


@pytest.mark.asyncio
async def test_memory_error_propagates(store: SystemKeyStore, backend: MemoryKeyring) -> None:
    with patch.object(backend, "get_password", side_effect=MemoryError), pytest.raises(MemoryError):
        await store.for_decryption(_KEY_ID)


@pytest.mark.asyncio
async def test_concurrent_first_use(tmp_path: Path, backend: MemoryKeyring) -> None:
    stores = [SystemKeyStore(tmp_path, backend_factory=lambda: backend) for _ in range(12)]
    async with asyncio.timeout(15):
        keys = await asyncio.gather(*(store.for_encryption() for store in stores))
    assert len(set(keys)) == 1
    assert backend.writes == 1
    assert await stores[0].for_decryption(keys[0].key_id) == keys[0]


@pytest.mark.asyncio
async def test_cancelled_write_keeps_lock_until_publication(
    tmp_path: Path, store: SystemKeyStore, backend: MemoryKeyring
) -> None:
    started, release = Event(), Event()
    write = backend.set_password

    def blocked_write(service: str, username: str, password: str) -> None:
        started.set()
        if not release.wait(5):
            raise TimeoutError
        write(service, username, password)

    # 取消只中断等待的协程，工作线程发布索引之前不能允许第二个写入者进入。
    with patch.object(backend, "set_password", side_effect=blocked_write):
        task = asyncio.create_task(store.for_encryption())
        try:
            assert await asyncio.to_thread(started.wait, 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            with pytest.raises(Timeout), FileLock(tmp_path / f"{_INDEX}.lock", timeout=0):
                pytest.fail("写入尚未完成时锁已被释放")
        finally:
            release.set()

        key = await asyncio.wait_for(store.for_encryption(), timeout=5)
        assert backend.writes == 1
        assert await store.for_decryption(key.key_id) == key


def test_master_key_generation_is_not_index_io(store: SystemKeyStore, backend: MemoryKeyring) -> None:
    with (
        patch.object(key_store, "token_bytes", side_effect=OSError("private-marker")),
        pytest.raises(CredentialKeyringError) as failure,
    ):
        asyncio.run(store.for_encryption())
    assert failure.value.error is CredentialCode.KEY_GENERATION
    assert "private-marker" not in "".join(format_exception(failure.value))
    assert backend.writes == 0


def test_index_permission_is_distinct(store: SystemKeyStore, backend: MemoryKeyring) -> None:
    with patch.object(Path, "mkdir", side_effect=PermissionError()), pytest.raises(CredentialKeyringError) as failure:
        asyncio.run(store.for_encryption())
    assert failure.value.error is CredentialCode.INDEX_PERMISSION
    assert backend.writes == 0
