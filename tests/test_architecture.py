"""Guards the layering rules from CLAUDE.md, so a violation fails `make check`."""

import ast
from importlib.util import resolve_name
from pathlib import Path

SRC_DIR = Path(__file__).parent.parent / "src"
CORE_DIR = SRC_DIR / "cloud" / "core"
FORBIDDEN = "cloud.modules"


def imported_names(source: str, package: str) -> list[str]:
    """Absolute names of everything `source` imports, as seen from `package`."""
    names: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            names.append(base)
            # `from cloud import modules` imports a module via its alias name.
            names.extend(f"{base}.{alias.name}" for alias in node.names)
    return names


def is_forbidden(name: str) -> bool:
    return name == FORBIDDEN or name.startswith(FORBIDDEN + ".")


def imports_modules(source: str) -> bool:
    return any(is_forbidden(name) for name in imported_names(source, "cloud.core"))


def package_of(path: Path) -> str:
    return ".".join(path.parent.relative_to(SRC_DIR).parts)


def test_core_never_imports_modules() -> None:
    offenders = [
        f"{path.relative_to(SRC_DIR)}: {name}"
        for path in CORE_DIR.rglob("*.py")
        for name in imported_names(path.read_text(), package_of(path))
        if is_forbidden(name)
    ]
    assert offenders == []


def test_detects_every_way_of_importing_modules() -> None:
    sources = [
        "import cloud.modules.notes.repo",
        "from cloud.modules import notes",
        "from cloud import modules",
        "from ..modules import notes",
        "from .. import modules",
    ]
    for source in sources:
        assert imports_modules(source), source


def test_allows_imports_within_core() -> None:
    allowed = ["from cloud.core import config", "from . import config", "import os"]
    for source in allowed:
        assert not imports_modules(source), source
