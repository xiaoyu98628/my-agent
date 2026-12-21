"""为凭据测试提供独立的内存密钥库和临时密钥索引。"""

from pathlib import Path

import pytest

from app.credentials.key_store import SystemKeyStore
from tests.credentials.memory_keyring import MemoryKeyring


@pytest.fixture
def backend() -> MemoryKeyring:
    return MemoryKeyring()


@pytest.fixture
def store(tmp_path: Path, backend: MemoryKeyring) -> SystemKeyStore:
    return SystemKeyStore(tmp_path, backend_factory=lambda: backend)
