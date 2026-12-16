"""验证启动层选用的配置文件以及重复启动行为。"""

from pathlib import Path

import pytest

from app.bootstrap import build


def test_startup_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "state"
    monkeypatch.setattr(build, "data_dir", lambda: directory)
    path = directory / "config.toml"

    first = build.load_startup_settings()
    assert first.config_file == path
    assert path.is_file()

    path.write_text('[app]\nname = "second"', encoding="utf-8")
    second = build.load_startup_settings()

    assert second.app.name == "second"
    assert first.app.name == "my-agent"
