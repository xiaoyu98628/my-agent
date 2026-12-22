"""使用临时索引和内存密钥库验证主密钥初始化中断后的恢复、互斥与冲突保护。"""

import asyncio
import os
from multiprocessing import get_context
from multiprocessing.connection import Connection
from pathlib import Path
from unittest.mock import patch

import pytest
from keyring.errors import KeyringLocked, PasswordSetError

from app.credentials.codes import CredentialCode
from app.credentials.errors import CredentialKeyInvalidError, CredentialKeyNotFoundError, CredentialKeyringError
from app.credentials.key_store import MasterKey, SystemKeyStore
from tests.credentials.memory_keyring import MemoryKeyring

_INDEX = "credential-key-id"
_PENDING = "credential-key-id.pending"
_KEY = MasterKey(bytes(range(32)))
_ENTRY = (f"my-agent.credentials.v1.{_KEY.key_id}", "master")


def _reopen(path: Path, backend: MemoryKeyring) -> SystemKeyStore:
    return SystemKeyStore(path, backend_factory=lambda: backend)


def _assert_published(path: Path, backend: MemoryKeyring, key: MasterKey) -> None:
    assert (path / _INDEX).read_bytes() == key.key_id.encode("ascii")
    assert not (path / _PENDING).exists()
    assert backend.entries == {(f"my-agent.credentials.v1.{key.key_id}", "master"): key.material.hex()}
    assert backend.writes == 1


def test_pending_publication_failure_prevents_keyring_write(
    tmp_path: Path, store: SystemKeyStore, backend: MemoryKeyring
) -> None:
    with patch.object(Path, "hardlink_to", side_effect=OSError("link failed")), pytest.raises(CredentialKeyringError):
        asyncio.run(store.for_encryption())
    assert not (tmp_path / _INDEX).exists()
    assert not (tmp_path / _PENDING).exists()
    assert backend.writes == 0 and not backend.entries
    key = asyncio.run(_reopen(tmp_path, backend).for_encryption())
    _assert_published(tmp_path, backend, key)


@pytest.mark.parametrize("written", [False, True], ids=["before-write", "after-write"])
def test_ambiguous_write_failure_checks_pending_before_retry(
    tmp_path: Path, store: SystemKeyStore, backend: MemoryKeyring, written: bool
) -> None:
    pending = tmp_path / _PENDING
    write = backend.set_password

    def fail(service: str, username: str, password: str) -> None:
        # 后端可以在实际写入之前或之后报告同一种错误。
        assert pending.read_text() == MasterKey(bytes.fromhex(password)).key_id
        if written:
            write(service, username, password)
        raise PasswordSetError("write interrupted")

    with patch.object(backend, "set_password", side_effect=fail), pytest.raises(CredentialKeyringError):
        asyncio.run(store.for_encryption())
    assert not (tmp_path / _INDEX).exists()
    original = pending.read_text()
    assert backend.writes == int(written)

    key = asyncio.run(_reopen(tmp_path, backend).for_encryption())
    assert (key.key_id == original) is written
    _assert_published(tmp_path, backend, key)


@pytest.mark.parametrize(
    "result", [None, "invalid", "00" * 32, KeyringLocked()], ids=["missing", "invalid", "wrong", "locked"]
)
def test_failed_verification_recovers_from_same_backend(
    tmp_path: Path, store: SystemKeyStore, backend: MemoryKeyring, result: str | None | KeyringLocked
) -> None:
    error = CredentialKeyringError if isinstance(result, KeyringLocked) else CredentialKeyInvalidError
    with patch.object(backend, "get_password", side_effect=[None, result]), pytest.raises(error):
        asyncio.run(store.for_encryption())
    assert not (tmp_path / _INDEX).exists()
    original = (tmp_path / _PENDING).read_text()
    key = asyncio.run(_reopen(tmp_path, backend).for_encryption())
    assert key.key_id == original
    _assert_published(tmp_path, backend, key)


@pytest.mark.asyncio
async def test_repeated_publication_failure_then_concurrent_recovery(tmp_path: Path, backend: MemoryKeyring) -> None:
    index = tmp_path / _INDEX
    pending = tmp_path / _PENDING
    link = Path.hardlink_to

    def fail_final(path: Path, target: Path) -> None:
        if path == index:
            raise OSError("index unavailable")
        link(path, target)

    with patch.object(Path, "hardlink_to", fail_final):
        for _ in range(2):
            with pytest.raises(CredentialKeyringError):
                await _reopen(tmp_path, backend).for_encryption()
            assert not index.exists()
            assert backend.writes == len(backend.entries) == 1
            assert (f"my-agent.credentials.v1.{pending.read_text()}", "master") in backend.entries

    original = pending.read_text()
    async with asyncio.timeout(15):
        keys = await asyncio.gather(*(_reopen(tmp_path, backend).for_encryption() for _ in range(8)))
    assert {key.key_id for key in keys} == {original}
    _assert_published(tmp_path, backend, keys[0])


def test_cleanup_failure_after_publication_keeps_both_ids(
    tmp_path: Path, store: SystemKeyStore, backend: MemoryKeyring
) -> None:
    pending = tmp_path / _PENDING
    unlink = Path.unlink

    def fail_cleanup(path: Path, missing_ok: bool = False) -> None:
        if path == pending:
            raise PermissionError("cleanup failed")
        unlink(path, missing_ok=missing_ok)

    with patch.object(Path, "unlink", fail_cleanup), pytest.raises(CredentialKeyringError):
        asyncio.run(store.for_encryption())
    original = (tmp_path / _INDEX).read_text()
    assert pending.read_text() == original

    key = asyncio.run(_reopen(tmp_path, backend).for_encryption())
    assert key.key_id == original
    _assert_published(tmp_path, backend, key)


@pytest.mark.parametrize("stage", ["locked", "invalid", "mismatch"])
def test_unavailable_or_invalid_pending_key_is_not_replaced(
    tmp_path: Path, store: SystemKeyStore, backend: MemoryKeyring, stage: str
) -> None:
    pending = tmp_path / _PENDING
    pending.write_text(_KEY.key_id)
    if stage == "locked":
        with patch.object(backend, "get_password", side_effect=KeyringLocked()), pytest.raises(CredentialKeyringError):
            asyncio.run(store.for_encryption())
    else:
        backend.entries[_ENTRY] = "invalid" if stage == "invalid" else "00" * 32
        with pytest.raises(CredentialKeyInvalidError):
            asyncio.run(store.for_encryption())

    assert pending.read_text() == _KEY.key_id
    assert not (tmp_path / _INDEX).exists()
    assert backend.writes == 0


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        ("bad-id", CredentialCode.INDEX_INVALID),
        ("symlink", CredentialCode.INDEX_SYMLINK),
        ("conflict", CredentialCode.INDEX_CONFLICT),
        ("missing-current", CredentialCode.KEY_MISSING),
    ],
)
def test_recovery_refuses_inconsistent_state(
    tmp_path: Path, store: SystemKeyStore, backend: MemoryKeyring, stage: str, expected: CredentialCode
) -> None:
    index, pending = tmp_path / _INDEX, tmp_path / _PENDING
    if stage == "symlink":
        try:
            pending.symlink_to(tmp_path / "missing")
        except (NotImplementedError, PermissionError) as exc:
            pytest.skip(f"当前环境无法创建文件符号链接：{exc}")
    else:
        pending.write_text("invalid" if stage == "bad-id" else _KEY.key_id)
    if stage in {"conflict", "missing-current"}:
        index.write_text("f" * 64 if stage == "conflict" else _KEY.key_id)

    before = {p.name: p.read_bytes() for p in (index, pending) if p.exists()}
    error = CredentialKeyNotFoundError if stage == "missing-current" else CredentialKeyInvalidError
    with pytest.raises(error) as caught:
        asyncio.run(store.for_encryption())
    assert caught.value.error is expected
    assert {p.name: p.read_bytes() for p in (index, pending) if p.exists()} == before
    assert pending.is_symlink() == (stage == "symlink")
    assert backend.writes == 0


def test_decryption_never_promotes_pending_key(tmp_path: Path, store: SystemKeyStore, backend: MemoryKeyring) -> None:
    (tmp_path / _PENDING).write_text(_KEY.key_id)
    backend.entries[_ENTRY] = _KEY.material.hex()
    assert asyncio.run(store.for_decryption(_KEY.key_id)) == _KEY
    assert (tmp_path / _PENDING).read_text() == _KEY.key_id
    assert not (tmp_path / _INDEX).exists()
    assert backend.writes == 0


def _exit_after_write(path: Path, channel: Connection) -> None:
    class InterruptedBackend(MemoryKeyring):
        def set_password(self, service: str, username: str, password: str) -> None:
            # 仅将本次随机测试条目交给父进程的内存后端，不落盘。
            channel.send((service, username, password))
            if channel.poll(10) and channel.recv() == "stored":
                os._exit(67)
            raise TimeoutError("父进程未确认写入")

    asyncio.run(SystemKeyStore(path, backend_factory=InterruptedBackend).for_encryption())


def test_process_exit_after_write_recovers_without_second_key(tmp_path: Path, backend: MemoryKeyring) -> None:
    # 直接退出子进程，跳过 Python 异常清理，验证下一次打开可以重新取得文件锁。
    ctx = get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_exit_after_write, args=(tmp_path, child))
    with parent, child:
        process.start()
        child.close()
        try:
            assert parent.poll(10)
            backend.set_password(*parent.recv())
            parent.send("stored")
            process.join(timeout=10)
            assert process.exitcode == 67
        finally:
            if process.is_alive():
                process.kill()
                process.join(timeout=5)
            process.close()

    assert not (tmp_path / _INDEX).exists()
    original = (tmp_path / _PENDING).read_text()
    key = asyncio.run(_reopen(tmp_path, backend).for_encryption())
    assert key.key_id == original
    _assert_published(tmp_path, backend, key)
