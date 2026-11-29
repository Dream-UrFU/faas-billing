"""Правила слоёв из ARCHITECTURE.md (раздел 4) проверяются по импортам в исходниках.

- domain и pricing не импортируют FastAPI, SQLAlchemy, NATS, Pydantic и другие фреймворки;
- pricing не импортирует ничего из проекта, domain — только pricing;
- Pydantic используется только в слое api (и в config.py: pydantic-settings);
- в pricing нет float: ни литералов вроде 0.5, ни вызовов float().
"""

import ast
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[2] / "src" / "faas_billing"

FRAMEWORKS = {
    "fastapi",
    "starlette",
    "sqlalchemy",
    "asyncpg",
    "alembic",
    "nats",
    "pydantic",
    "pydantic_settings",
    "structlog",
    "prometheus_client",
}


def _modules_in(path: Path) -> list[Path]:
    return sorted(path.rglob("*.py"))


def _imported_names(source: Path) -> set[str]:
    tree = ast.parse(source.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None and node.level == 0:
            names.add(node.module)
    return names


def _top(name: str) -> str:
    return name.split(".")[0]


@pytest.mark.parametrize("layer", ["domain", "pricing"])
def test_pure_layers_do_not_import_frameworks(layer: str) -> None:
    for module in _modules_in(PACKAGE / layer):
        bad = {name for name in _imported_names(module) if _top(name) in FRAMEWORKS}
        assert not bad, f"{module.relative_to(PACKAGE)} импортирует {sorted(bad)}"


@pytest.mark.parametrize(
    ("layer", "allowed"),
    [
        ("pricing", {"faas_billing.pricing"}),
        ("domain", {"faas_billing.domain", "faas_billing.pricing"}),
    ],
)
def test_pure_layers_import_only_allowed_project_modules(layer: str, allowed: set[str]) -> None:
    for module in _modules_in(PACKAGE / layer):
        project = {name for name in _imported_names(module) if _top(name) == "faas_billing"}
        bad = {name for name in project if not any(name.startswith(a) for a in allowed)}
        assert not bad, f"{module.relative_to(PACKAGE)} импортирует {sorted(bad)}"


def test_pydantic_only_in_api_layer() -> None:
    for module in _modules_in(PACKAGE):
        relative = module.relative_to(PACKAGE)
        if relative.parts[0] == "api" or relative == Path("config.py"):
            continue
        bad = {n for n in _imported_names(module) if _top(n) in {"pydantic", "pydantic_settings"}}
        assert not bad, f"{relative} импортирует {sorted(bad)}"


def test_pricing_has_no_float() -> None:
    for module in _modules_in(PACKAGE / "pricing"):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            assert not (isinstance(node, ast.Constant) and isinstance(node.value, float)), (
                f"{module.name}:{node.lineno} float-литерал {node.value!r}"
            )
            assert not (isinstance(node, ast.Name) and node.id == "float"), (
                f"{module.name}:{node.lineno} использует float"
            )
