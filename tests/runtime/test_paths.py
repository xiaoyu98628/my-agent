"""验证源码与安装场景下的数据目录选择。"""

from pathlib import Path

import pytest

from app.runtime import paths


@pytest.mark.parametrize("project_name", ["my-agent", "other", None])
def test_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project_name: str | None) -> None:
    root = tmp_path / "package"
    home = tmp_path / "home"
    root.mkdir()

    if project_name is not None:
        metadata = f'[project]\nname = "{project_name}"\n'
        (root / "pyproject.toml").write_text(metadata, encoding="utf-8")

    monkeypatch.setattr(paths, "__file__", str(root / "app" / "runtime" / "paths.py"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)

    expected = root if project_name == "my-agent" else home
    assert paths.data_dir() == expected / ".my-agent"
    assert paths.default_config_file() == expected / ".my-agent" / "config.toml"
    assert not (expected / ".my-agent").exists()
