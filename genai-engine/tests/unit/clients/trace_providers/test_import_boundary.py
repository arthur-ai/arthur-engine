"""Trace sources are a client layer: the services that use them may import them, never
the other way round."""

import ast
from pathlib import Path

import pytest

import clients.trace_providers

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
def test_trace_providers_import_no_onboarding_or_chatbot_code() -> None:
    package = Path(clients.trace_providers.__file__).parent
    files = sorted(package.rglob("*.py"))
    assert files

    offending = [
        f"{path.name}: {module}"
        for path in files
        for module in _imported_modules(path)
        if any(module == f or module.startswith(f"{f}.") for f in FORBIDDEN)
    ]
    assert offending == []
