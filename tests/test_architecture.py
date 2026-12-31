"""检查生产代码、业务服务、存储核心和 stdio 的依赖边界。"""

import ast
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_APP = _ROOT / "app"
_BUSINESS = {"conversation", "credentials", "files", "model_provider", "workspace", "inference"}
_ENTRY_POINTS = {"main", "app.bootstrap", "app.stdio"}


def _imports(path: Path) -> Iterator[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                yield node.lineno, f"{node.module}.{alias.name}"


def test_production_import_boundaries() -> None:
    violations: list[str] = []
    for path in [_ROOT / "main.py", *sorted(_APP.rglob("*.py"))]:
        relative = path.relative_to(_ROOT)
        forbidden = {"tests", "pytest", "pytest_asyncio", "unittest.mock"}
        # Alembic 环境负责装配模型，独立于存储核心，仍须遵守生产和测试隔离。
        if path.is_relative_to(_APP / "storage") and not path.is_relative_to(_APP / "storage/migrations"):
            forbidden.update(_ENTRY_POINTS)
            forbidden.update(f"app.{name}" for name in _BUSINESS)
        elif any(path.is_relative_to(_APP / name) for name in _BUSINESS):
            forbidden.update(_ENTRY_POINTS)

        for line, module in _imports(path):
            if any(module == name or module.startswith(f"{name}.") for name in forbidden):
                violations.append(f"{relative}:{line} 导入了 {module}")

    assert not violations, "\n".join(violations)


def test_stdio_imports_do_not_load_business_handlers(tmp_path: Path) -> None:
    # 新解释器中检测间接依赖，避免 pytest 收集阶段已加载的服务影响判断。
    script = """
import sys
sys.path.insert(0, sys.argv[1])
import app.stdio.server
import app.stdio.router
forbidden = {
    "app.stdio.methods",
    "app.bootstrap",
    "app.storage",
    "app.credentials.service",
    "app.workspace.service",
    "app.model_provider.provider_service",
    "app.model_provider.model_service",
    "app.inference.client",
}
loaded = forbidden.intersection(sys.modules)
assert not loaded, sorted(loaded)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(_ROOT)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
