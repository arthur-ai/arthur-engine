"""Trace sources, the trace tools, the tool loop and the catalog are shared layers: the
onboarding analysis and the chatbot may import them, never the other way round."""

import ast
from pathlib import Path
from types import ModuleType

import pytest

import catalog
import clients.trace_providers
import services.internal_agent
import services.trace_tools

FORBIDDEN = ("services.onboarding", "services.chatbot")


def _imported_modules(path: Path) -> list[str]:
    modules = []
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            modules += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    return modules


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
        for module in _imported_modules(path)
        if any(module == f or module.startswith(f"{f}.") for f in FORBIDDEN)
    ]
    assert offending == []
