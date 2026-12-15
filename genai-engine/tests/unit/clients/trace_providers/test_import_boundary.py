"""Trace sources, the trace tools, the tool loop and the catalog are shared layers: the
onboarding analysis and the chatbot may import them, never the other way round."""

import ast
from importlib.util import resolve_name
from pathlib import Path
from types import ModuleType

import pytest

import catalog
import clients.trace_providers
import services.internal_agent
import services.trace_tools

FORBIDDEN = ("services.onboarding", "services.chatbot")
SRC = Path(catalog.__file__ or "").parent.parent


def _imported_modules(path: Path, package: str) -> list[str]:
    """Every module `path`, a file of `package`, imports, and each name a from-import
    takes from one, as it may be a module too; relative imports resolved."""
    modules = []
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            modules += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            modules += [base, *(f"{base}.{alias.name}" for alias in node.names)]
    return modules


def _package_of(path: Path) -> str:
    return ".".join(path.parent.relative_to(SRC).parts)


@pytest.mark.unit_tests
def test_the_guard_sees_a_package_named_in_a_from_import_and_relative_imports(
    tmp_path: Path,
) -> None:
    path = tmp_path / "module.py"
    path.write_text(
        "from services import onboarding\nfrom ..chatbot import chatbot_service\n"
    )

    modules = _imported_modules(path, "services.trace_tools")

    assert "services.onboarding" in modules
    assert "services.chatbot.chatbot_service" in modules


@pytest.mark.unit_tests
@pytest.mark.parametrize(
    "package",
    [
        clients.trace_providers,
        services.trace_tools,
        services.internal_agent,
        catalog,
    ],
)
def test_shared_packages_import_no_onboarding_or_chatbot_code(
    package: ModuleType,
) -> None:
    assert package.__file__ is not None
    files = sorted(Path(package.__file__).parent.rglob("*.py"))
    assert files

    offending = [
        f"{path.name}: {module}"
        for path in files
        for module in _imported_modules(path, _package_of(path))
        if any(module == f or module.startswith(f"{f}.") for f in FORBIDDEN)
    ]
    assert offending == []


@pytest.mark.unit_tests
def test_the_sent_source_depends_on_the_trace_source_contract_not_the_engines() -> None:
    # What both sources share lives in the contract module: a change to the
    # database-backed source cannot break the source of traces sent.
    package = clients.trace_providers
    assert package.__file__ is not None
    path = Path(package.__file__).parent / "sent_source.py"

    modules = _imported_modules(path, _package_of(path))

    assert "clients.trace_providers.trace_source" in modules
    assert not [m for m in modules if m.startswith("clients.trace_providers.engine")]
