"""子进程执行 Provider（B2 隔离层）。

⚠️ 隔离级别诚实声明（修订要求）：
- LocalProcessProvider 在宿主机上直接启动子进程，
  叠加 core/security.py 的应用层访问控制（工作区白名单 + 命令白名单 +
  输出上限 + 超时终止），**不构成操作系统级沙箱**。
- DockerPytestProvider 仅隔离经批准的 pytest 运行，使用本机 Docker 引擎，
  挂载只读快照。其他工具仍在宿主运行。不得向 API 容器暴露 Docker 套接字。

职责：受控地启动 argv 子进程——超时终止（含进程树）、输出字节上限、
退出码与耗时采集。不提供 shell（无字符串拼接命令，无注入面）。
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from app.core.logging import get_logger

logger = get_logger(__name__)


@dataclass
class RunResult:
    argv: list[str]
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    timed_out: bool = False
    truncated: bool = False
    killed: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return (not self.timed_out) and (not self.killed) and self.exit_code == 0


async def _kill_tree(pid: int) -> None:
    """Windows 进程树终止；POSIX 退化为进程组终止。"""
    import subprocess
    import sys

    try:
        if sys.platform == "win32":
            await asyncio.to_thread(
                subprocess.run,
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=10,
            )
        else:
            import os
            import signal

            os.killpg(pid, signal.SIGKILL)
    except Exception as exc:  # noqa: BLE001 - 终止失败仅记录，不掩盖主流程
        logger.warning("进程树终止失败 pid=%s: %s", pid, exc)


class SandboxProvider(ABC):
    """受控执行接口。"""

    @abstractmethod
    async def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout_seconds: int,
        output_limit_bytes: int,
    ) -> RunResult: ...


class LocalProcessProvider(SandboxProvider):
    """本地子进程实现（MVP）。隔离级别见模块 docstring 的诚实声明。"""

    def __init__(self) -> None:
        self._last = None  # 最近 RunResult（调试/测试断言用）

    async def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        timeout_seconds: int,
        output_limit_bytes: int,
    ) -> RunResult:
        start = time.perf_counter()
        result = RunResult(argv=[str(a) for a in argv])
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            start_new_session=os.name != "nt",
            env={**{key: os.environ[key] for key in
                    ("SystemRoot", "PATH", "TEMP", "TMP", "LANG") if key in os.environ},
                 "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                 "GIT_CEILING_DIRECTORIES": str(cwd.resolve().parent)},

            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err, truncated = await asyncio.wait_for(
                self._collect(proc, output_limit_bytes), timeout=timeout_seconds
            )
            result.stdout, result.stderr, result.truncated = out, err, truncated
            result.exit_code = proc.returncode
        except asyncio.CancelledError:
            await _kill_tree(proc.pid)
            await proc.communicate()
            raise
        except asyncio.TimeoutError:
            result.timed_out = True
            await _kill_tree(proc.pid)
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=5)
                result.stdout = (out or b"").decode("utf-8", "replace")[:output_limit_bytes]
                result.stderr = (err or b"").decode("utf-8", "replace")[:output_limit_bytes]
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001 - 启动失败等
            result.killed = True
            result.stderr = f"spawn failed: {exc}"
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        result.duration_ms = int((time.perf_counter() - start) * 1000)
        self._last = result
        return result

    async def _collect(self, proc, limit: int):
        """限长读取：超限即终止进程并返回已读内容（防止管道阻塞）。"""

        async def _read_stream(stream) -> tuple[str, bool]:
            chunks: list[bytes] = []
            total = 0
            truncated = False
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total >= limit:
                    chunks.append(chunk[: max(0, limit - (total - len(chunk)))])
                    truncated = True
                    if proc.returncode is None:
                        await _kill_tree(proc.pid)
                        while await stream.read(65536):
                            pass
                    break
                chunks.append(chunk)
            return b"".join(chunks).decode("utf-8", "replace"), truncated

        out_task = asyncio.create_task(_read_stream(proc.stdout))
        err_task = asyncio.create_task(_read_stream(proc.stderr))
        out, err = await asyncio.gather(out_task, err_task)
        await proc.wait()
        truncated = out[1] or err[1]
        return out[0], err[0], truncated


class DockerPytestProvider(SandboxProvider):
    """Run only the approved pytest command, never fall back to host execution."""

    image = "evocode-pytest:1"
    endpoint = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"

    @staticmethod
    def _snapshot(source: Path, target: Path) -> None:
        # 不把宿主工作区直接挂入容器。快照限制文件数量、总字节数和特殊文件，
        # 不包含链接、凭据、版本库元数据或依赖缓存。
        from app.core.security import SecurityViolation, WorkspaceGuard, protected_name

        guard = WorkspaceGuard(source)
        target.mkdir()
        if os.name != "nt":
            target.chmod(0o755)
        remaining = 32 * 1024 * 1024
        for index, path in enumerate(source.rglob("*")):
            if index >= 4000:
                raise SecurityViolation("工作区条目超过容器快照上限")
            relative = path.relative_to(source)
            if any(protected_name(p) or p in {"__pycache__", ".venv", "node_modules"}
                   for p in relative.parts):
                continue
            if path.is_symlink() or path.is_junction():
                raise SecurityViolation("容器快照禁止链接")
            resolved = guard.resolve(source, relative.as_posix())
            dest = target / relative
            if resolved.is_dir():
                dest.mkdir(exist_ok=True)
                if os.name != "nt":
                    dest.chmod(0o755)
                continue
            if not stat.S_ISREG(resolved.stat().st_mode):
                raise SecurityViolation("容器快照仅支持普通文件")
            with resolved.open("rb") as stream:
                body = stream.read(remaining + 1)
            remaining -= len(body)
            if remaining < 0:
                raise SecurityViolation("工作区超过容器快照 32 MiB 上限")
            dest.write_bytes(body)
            if os.name != "nt":
                dest.chmod(0o644)

    @classmethod
    def _command(cls, docker, stage, cwd, argv):
        from app.core.security import SecurityViolation

        if argv[:3] != [sys.executable, "-m", "pytest"] or any(c in str(stage) for c in ',"\r\n'):
            raise SecurityViolation("容器仅支持 pytest 与无歧义的快照路径")
        args = []
        for arg in argv[3:]:
            if Path(arg).is_absolute():
                try:
                    arg = "/work/" + Path(arg).resolve().relative_to(cwd).as_posix()
                except ValueError:
                    raise SecurityViolation("pytest 路径越界") from None
            args.append(arg)
        return [
            docker, "--host", cls.endpoint, "run", "--pull=never", "--rm",
            "--cidfile", str(stage / "container.id"),
            "--network=none", "--read-only", "--user=65534:65534", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--cpus=1", "--pids-limit=64",
            "--memory=512m", "--memory-swap=512m", "--log-driver=none",
            "--tmpfs", "/tmp:rw,noexec,nodev,nosuid,size=64m",
            "--mount", f"type=bind,source={stage / 'snapshot'},target=/work,readonly",
            cls.image, *args,
        ]

    @classmethod
    async def _cleanup(cls, docker, stage):
        # 只清理 Docker 自己写入到本次私有临时目录的容器 ID。
        try:
            cid = (stage / "container.id").read_text(encoding="ascii").strip()
        except FileNotFoundError:
            return
        if not re.fullmatch("[a-f0-9]{64}", cid):
            logger.warning("Docker 未写入完整容器 ID，请检查测试容器状态")
            return
        result = await LocalProcessProvider().run(
            [docker, "--host", cls.endpoint, "container", "rm", "--force", cid],
            cwd=stage, timeout_seconds=10, output_limit_bytes=4096)
        if not result.ok and "No such container" not in result.stderr:
            logger.warning("未能确认测试容器清理完成 id=%s", cid[:12])

    async def run(self, argv, *, cwd, timeout_seconds, output_limit_bytes):
        docker = shutil.which("docker")
        if not docker:
            return RunResult(argv=argv, killed=True, stderr="找不到 Docker CLI，已拒绝执行")
        cwd = cwd.resolve()
        with tempfile.TemporaryDirectory(prefix="evocode_pytest_") as folder:
            stage = Path(folder)
            if stage.is_relative_to(cwd):
                raise ValueError("请将临时目录放在任务工作区以外")
            command = self._command(docker, stage, cwd, argv)
            self._snapshot(cwd, stage / "snapshot")
            interrupted = True
            try:
                result = await LocalProcessProvider().run(
                    command, cwd=stage, timeout_seconds=timeout_seconds,
                    output_limit_bytes=output_limit_bytes)
                interrupted = result.timed_out or result.killed or result.truncated
                if result.truncated:
                    result.killed = True
                result.argv = argv
                return result
            finally:
                if interrupted:
                    await asyncio.shield(self._cleanup(docker, stage))
