"""No daemon required. The actual runtime smoke test is python -m runner.check."""
import sys

import pytest
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.core.sandbox import DockerPytestProvider
from app.core.security import SecurityViolation
from app.tools.base import ToolContext
from app.tools.workspace_tools import _PYTEST_BASE_ARGV, _run_tests


def test_docker_runner_configuration():
    with pytest.raises(ValidationError):
        Settings(PYTEST_RUNNER="unknown")


def test_docker_runner_command(tmp_path):
    cwd = tmp_path / "source"
    stage = tmp_path / "stage"
    test = cwd / "tests" / "test_sample.py"
    args = DockerPytestProvider._command("docker", stage, cwd, [*_PYTEST_BASE_ARGV, str(test)])
    assert {"--pull=never", "--rm", "--network=none", "--read-only", "--cap-drop=ALL",
            "--user=65534:65534", "--pids-limit=64", "--cpus=1", "--memory=512m",
            "--security-opt=no-new-privileges"}.issubset(args)
    assert args[args.index("--mount") + 1].endswith("target=/work,readonly")
    assert args[-1] == "/work/tests/test_sample.py"
    assert args[args.index(DockerPytestProvider.image)+1:] == [*_PYTEST_BASE_ARGV[3:], args[-1]]
    with pytest.raises(SecurityViolation):
        DockerPytestProvider._command("docker", stage, cwd, [sys.executable, "-c", "pass"])
    with pytest.raises(SecurityViolation):
        DockerPytestProvider._command("docker", stage, cwd, [*_PYTEST_BASE_ARGV, str(stage)])


def test_snapshot_excludes_credentials_and_git(tmp_path):
    cwd = tmp_path / "source"
    target = tmp_path / "snapshot"
    (cwd / ".git").mkdir(parents=True)
    (cwd / "test.py").write_text("pass")
    (cwd / ".env.dev").write_text("private")
    (cwd / ".git" / "config").write_text("private")
    DockerPytestProvider._snapshot(cwd, target)
    assert list(target.iterdir()) == [target / "test.py"]
    assert (target / "test.py").read_text() == "pass"


async def test_docker_absent_never_falls_back_to_local(monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "PYTEST_RUNNER", "docker")
    monkeypatch.setattr("app.core.sandbox.shutil.which", lambda exe: None)
    ctx = ToolContext("run", "task", tmp_path, 5, 8192)
    result = await _run_tests(ctx, {})
    assert not result.ok and result.output["runner"] == "docker"
    assert "Docker CLI" in result.output["logTail"]
    assert result.output["exitCode"] is None
