"""Explicit, opt-in integration probe: python -m runner.check after building the image."""
import asyncio
from pathlib import Path
import re
import subprocess
import tempfile

from app.core.sandbox import DockerPytestProvider
from app.tools.workspace_tools import _PYTEST_BASE_ARGV


class Probe(DockerPytestProvider):
    cleaned_id = None

    async def _cleanup(self, docker, stage):
        self.cleaned_id = (stage / "container.id").read_text(encoding="ascii").strip()
        await super()._cleanup(docker, stage)


async def main():
    provider = Probe()
    with tempfile.TemporaryDirectory(prefix="evocode_check_") as folder:
        cwd = Path(folder)
        test = cwd / "test_isolation.py"
        test.write_text(
            """import os
import socket
from pathlib import Path
import pytest


def test_isolation(tmp_path):
    assert os.getuid() == 65534
    assert all(name == 'lo' for _, name in socket.if_nameindex())
    assert not Path('.env').exists()
    assert not Path('/var/run/docker.sock').exists()
    with pytest.raises(OSError):
        Path('blocked').write_text('denied')
    (tmp_path / 'sample').write_text('allowed')
""", encoding="utf-8")
        (cwd / ".env").write_text("excluded", encoding="utf-8")
        args = [*_PYTEST_BASE_ARGV, str(test)]
        success = await provider.run(args, cwd=cwd, timeout_seconds=40, output_limit_bytes=8192)
        print("pytest exit", success.exit_code, success.stdout, success.stderr, flush=True)
        assert success.ok and "1 passed" in success.stdout and not (cwd/"blocked").exists()
        test.write_text("def test_failure():\n    assert 1 == 2\n", encoding="utf-8")
        failure = await provider.run(args, cwd=cwd, timeout_seconds=30, output_limit_bytes=8192)
        print("negative control exit", failure.exit_code, flush=True)
        assert failure.exit_code == 1 and "1 failed" in failure.stdout
        test.write_text("def test_timeout():\n    import time\n    time.sleep(60)\n", encoding="utf-8")
        timeout = await provider.run(args, cwd=cwd, timeout_seconds=6, output_limit_bytes=8192)
        assert timeout.timed_out and re.fullmatch("[a-f0-9]{64}", provider.cleaned_id)
        probe = subprocess.run(
            ["docker", "--host", provider.endpoint, "container", "inspect", "--format", "{{.Id}}",
             provider.cleaned_id], capture_output=True, timeout=15)
        assert probe.returncode != 0 and b"No such" in probe.stderr
        print("timeout and container removal verified", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
