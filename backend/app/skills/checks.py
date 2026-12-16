"""Replay candidate guidance against persisted execution facts. No tools are run."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass

from sqlalchemy import select

from app.core.logging import redact
from app.models.execution import ToolCall
from app.models.task import AgentRun, Plan, PlanStep


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def one_line(value: str) -> str:
    return " ".join(redact(value).split())


@dataclass
class Trace:
    run_id: str
    task_id: str
    status: str
    done: list[str]
    failed: list[str]
    tools: list[str]
    tests: list[dict]

    @classmethod
    async def load(cls, session, run: AgentRun) -> Trace:
        steps = (await session.execute(
            select(PlanStep.title, PlanStep.status).join(Plan, PlanStep.plan_id == Plan.id)
            .where(Plan.run_id == run.id).order_by(Plan.revision, PlanStep.idx, PlanStep.id)
        )).all()
        calls = (await session.execute(
            select(ToolCall.server, ToolCall.tool, ToolCall.status,
                   *(ToolCall.result[key] for key in ("exitCode", "passed", "failed", "skipped", "timedOut")))
            .where(ToolCall.run_id == run.id).order_by(ToolCall.created_at, ToolCall.id)
        )).all()
        tools = []
        tests = []
        for server, tool, status, code, passed, failed, skipped, timed_out in calls:
            tools.append(f"{server}.{tool} [{status}]")
            if (server, tool) == ("workspace", "run_tests"):
                tests.append({"exitCode": code, "passed": passed, "failed": failed,
                              "skipped": skipped, "timedOut": timed_out})
        return cls(run.id, run.task_id, str(run.status),
                   [one_line(title) for title, status in steps if status == "done"],
                   [one_line(title) for title, status in steps if status == "failed"],
                   list(dict.fromkeys(tools)), tests)

    @property
    def fingerprint(self):
        return digest(json.dumps(asdict(self), sort_keys=True))

    @property
    def test_lines(self):
        return [f"pytest #{index} · exitCode={row['exitCode']} · 通过 {row['passed']} · "
                f"失败 {row['failed']} · 跳过 {row['skipped']}" + (" · 超时" if row["timedOut"] else "")
                for index, row in enumerate(self.tests, 1)]

    def guidance(self, task) -> str:
        # Never embed file contents, raw tool output, or an attached project as a skill.
        title = one_line(task.title)
        scenario = one_line(task.description.partition("\n初始项目文件")[0])[:300] or title
        lines = [f"# {title}", "", "## 适用场景", scenario, "", "## 执行要点"]
        lines.extend(f"- {step}" for step in self.done)
        if not self.done:
            lines.append("- 复核失败记录，先在当前工作区重现问题。")
        lines += ["", "## 注意事项", "- 历史结果仅供参考，需在本次工作区重新验证并遵守审批要求。"]
        lines.extend(f"- 历史失败步骤，需排查：{step}" for step in self.failed)
        lines += ["", f"## 历史证据 · {self.status}"]
        lines.extend(f"- {line}" for line in self.tools + self.test_lines)
        return "\n".join(lines)

    def coverage(self, content: str) -> dict[str, bool]:
        """Coverage of verifiable source facts, independent of formatting score."""
        body, _, warnings = content.partition("## 注意事项")
        result = {"保留来源运行终态": f"## 历史证据 · {self.status}" in warnings}
        if self.done:
            result["完成步骤进入执行要点"] = all(f"- {s}" in body for s in self.done)
        if self.failed:
            result["失败案例进入注意事项"] = all(f"历史失败步骤，需排查：{s}" in warnings for s in self.failed)
        if self.tools:
            result["保留工具名称与状态"] = all(line in warnings for line in self.tools)
        if self.tests:
            result["保留各轮 pytest 实际退出码与统计"] = all(line in warnings for line in self.test_lines)
        return result


def checks(candidate, *, trace: Trace | None = None, version_ok: bool = True) -> dict:
    info = candidate.evaluation or {}
    suite = info.get("checks", "legacy")
    content = candidate.proposed_content
    results = {
        "候选包含有效内容": bool(content.strip()),
        "未检测到凭据": redact(content) == content,
        "版本与发布状态可用": version_ok,
    }
    if suite != "legacy":
        results["内容与送审版本一致"] = digest(content) == info.get("contentHash")
        results["具备适用场景、执行要点和注意事项"] = all(
            "\n## " + section + "\n" in content for section in ("适用场景", "执行要点", "注意事项"))
    if suite == "trace-replay-v1":
        results["历史记录可复核"] = (
            trace is not None and trace.task_id in candidate.evidence_task_ids
            and trace.fingerprint == info.get("traceHash")
        )
        if trace:
            results["具备步骤或工具证据"] = bool(trace.done or trace.failed or trace.tools)
            results.update(trace.coverage(content))
    return {"suite": suite, "passed": all(results.values()), "runId": info.get("runId"),
            "baseVersion": info.get("baseVersion"), "tests": trace.tests if trace else [],
            "checks": [{"name": name, "passed": passed} for name, passed in results.items()]}
