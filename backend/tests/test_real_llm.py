"""Negative controls for the live-only launcher. Never sends a request."""
import subprocess

import pytest

from app.core.config import get_settings
from scripts.real_llm import SEEDS, main, verify


@pytest.mark.parametrize("case", ["check", "feature", "repair"])
async def test_blocked_without_credentials(case, monkeypatch, capsys):
    monkeypatch.setattr(get_settings(), "GLM_API_KEY", "")
    assert await main(case) == 2
    captured = capsys.readouterr().out
    assert "BLOCKED" in captured and '"attempts": 0' in captured


def test_empty_evidence_cannot_pass(tmp_path):
    assert verify("feature", [], tmp_path) == "FAIL"


def test_repair_fixture_is_red_before_any_agent_edit(tmp_path):
    # Run only the static, trusted failure fixture. No agent output is executed.
    for name, content in SEEDS["repair"].items():
        (tmp_path / name).write_text(content, encoding="utf8")
    from app.tools.workspace_tools import _PYTEST_BASE_ARGV
    import os
    env = {key: os.environ[key] for key in ("SystemRoot", "PATH", "TEMP", "TMP") if key in os.environ}
    env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    run = subprocess.run(_PYTEST_BASE_ARGV, cwd=tmp_path, capture_output=True, env=env,
                         encoding="utf8", timeout=30)
    assert run.returncode == 1
    assert "2 failed" in run.stdout and "assert 10 == 21" in run.stdout
    assert "assert 15 == 0" in run.stdout
