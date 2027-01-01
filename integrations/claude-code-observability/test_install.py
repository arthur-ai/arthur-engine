"""
Black-box tests for install.sh

Run with:  python3 -m pytest integrations/claude-code-observability/test_install.py -v
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

INTEGRATION_DIR = Path(__file__).parent


def _install(home: Path) -> subprocess.CompletedProcess:
    # Run a copy, so that a developer's .env next to the installer is not read.
    source = home / "installer"
    source.mkdir()
    for name in ("install.sh", "claude_code_tracer.py", "requirements.txt"):
        shutil.copy(INTEGRATION_DIR / name, source)
    return subprocess.run(
        ["bash", str(source / "install.sh")],
        # PIP_NO_INDEX keeps the dependency step offline; its failure is only a warning.
        env={**os.environ, "HOME": str(home), "PIP_NO_INDEX": "1"},
        text=True,
        capture_output=True,
        check=False,
    )


def _settings_path(home: Path) -> Path:
    path = home / ".claude" / "settings.json"
    path.parent.mkdir()
    return path


def test_install_leaves_unparsable_settings_unchanged(tmp_path):
    """Break caught: a trailing comma makes the installer replace the user's settings."""
    settings_path = _settings_path(tmp_path)
    original = '{"permissions": {"deny": ["Read(./.env)"]},}\n'
    settings_path.write_text(original)

    result = _install(tmp_path)

    assert result.returncode != 0
    assert str(settings_path) in result.stderr
    assert settings_path.read_text() == original


def test_install_keeps_existing_settings_and_adds_hooks(tmp_path):
    settings_path = _settings_path(tmp_path)
    settings_path.write_text('{"permissions": {"deny": ["Read(./.env)"]}}')

    result = _install(tmp_path)

    assert result.returncode == 0, result.stderr
    settings = json.loads(settings_path.read_text())
    assert settings["permissions"] == {"deny": ["Read(./.env)"]}
    assert "PreToolUse" in settings["hooks"]
