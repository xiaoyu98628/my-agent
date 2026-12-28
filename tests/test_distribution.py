"""离线构建发行包，验证安装后的命令、默认配置和首次启动迁移。"""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

_ROOT = Path(__file__).resolve().parents[1]
_MIGRATIONS = _ROOT / "app/storage/migrations"


def _install_wheel(tmp_path: Path) -> Path:
    # 由源码包构建 wheel，避免只验证工作树直接打包的路径。
    output = tmp_path / "dist"
    target = tmp_path / "installed"
    # 内置后端与项目要求不匹配时，允许 uv 离线读取已缓存的 uv_build。
    uv = ["uv", "--offline", "--no-config", "--no-python-downloads"]
    subprocess.run(
        [*uv, "build", "--python", sys.executable, "--out-dir", output, _ROOT],
        cwd=tmp_path,
        check=True,
        timeout=60,
    )
    (wheel,) = output.glob("*.whl")
    subprocess.run(
        [*uv, "--no-cache", "pip", "install", "--python", sys.executable, "--no-deps", "--target", target, wheel],
        cwd=tmp_path,
        check=True,
        timeout=30,
    )
    return target


@pytest.mark.skipif(os.name != "posix", reason="安装后的 stdio 命令使用 POSIX 管道")
def test_installed_command_initializes_home(tmp_path: Path) -> None:
    target = _install_wheel(tmp_path)
    home = tmp_path / "home"
    home.mkdir()

    # 普通包优先于开发环境的可编辑安装，缺包时禁止回退到源码入口。
    assert (target / "app/__init__.py").is_file()
    assert not (target / "tests").exists()
    for script in (_MIGRATIONS / "versions").glob("*.py"):
        assert (target / script.relative_to(_ROOT)).read_bytes() == script.read_bytes()

    result = subprocess.run(
        [target / "bin/my-agent"],
        cwd=tmp_path,
        env={"HOME": str(home), "PYTHONPATH": str(target), "PYTHONNOUSERSITE": "1"},
        input=b'{"jsonrpc":"2.0","id":1,"method":"system.info"}\n',
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == b""
    assert json.loads(result.stdout) == {"jsonrpc": "2.0", "id": 1, "result": {"name": "my-agent"}}

    data = home / ".my-agent"
    template = _ROOT / "app/config/deploy/config.toml"
    assert (data / "config.toml").read_bytes() == template.read_bytes()

    # 以源码中的 head 为基准，防止包内丢失最新脚本后仍自洽地通过检查。
    head = ScriptDirectory(_MIGRATIONS).get_current_head()
    database = data / "my-agent.sqlite3"
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchall() == [(head,)]
