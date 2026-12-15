"""Skill 服务层（B5）：注册/版本/候选/审核/回滚 + 事件派生 + 反馈候选生成。

审核闸门（修订要求红线）：候选一经创建即为 pending，唯一发布路径是
review_candidate(approved)；任何代码路径都不允许未审核候选影响
skill.current_version。回滚通过创建新版本实现（版本历史完整、可审计）。

事件派生（无独立事件表，零迁移）：
- skill_versions → created / rolled_back（changelog 以「回滚到」开头）
- skill_candidates → proposed（pending）/ approved / rejected
"""

from __future__ import annotations

import difflib
import json
from datetime import datetime, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import (
    CandidateKind,
    CandidateStatus,
    SkillSource,
    SkillStatus,
    TaskStatus,
)
from app.core.exceptions import BizException
from app.core.response import ErrorCode
from app.models.execution import AgentExecutionLog
from app.models.skill import Skill, SkillCandidate, SkillEvaluation, SkillVersion
from app.models.task import AgentRun, AgentTask
from app.repositories.base import BaseRepository
from app.schemas.skills import (
    DiffFileOut,
    SkillCandidateOut,
    SkillCandidatePage,
    SkillEventListOut,
    SkillEventOut,
    SkillMetricsOut,
    SkillOut,
    SkillPage,
    SkillVersionDiffOut,
    SkillVersionListOut,
    SkillVersionOut,
    SkillVersionSourceOut,
)
from app.skills.checks import Trace, checks, digest, one_line


def _v(value) -> str:
    return str(value.value) if hasattr(value, "value") else str(value)


def _to_skill_out(skill: Skill, assigned: int, rate: float) -> SkillOut:
    return SkillOut(
        id=skill.id,
        name=skill.name,
        slug=skill.slug,
        description=skill.description,
        category=_v(skill.category),
        status=_v(skill.status),
        currentVersion=skill.current_version,
        metrics=SkillMetricsOut(
            usage_count=assigned,
            success_rate=rate,
            evolutions=skill.evolutions,
            avg_token_delta=skill.avg_token_delta,
        ),
        createdAt=skill.created_at,
        updatedAt=skill.updated_at,
    )


def _to_version_out(v: SkillVersion) -> SkillVersionOut:
    return SkillVersionOut(
        id=v.id,
        skillId=v.skill_id,
        version=v.version,
        changelog=v.changelog,
        content=v.content,
        source=SkillVersionSourceOut(type=_v(v.source_type), refId=v.source_ref_id),
        evalScore=float(v.eval_score) if v.eval_score is not None else None,
        createdAt=v.created_at,
    )


def _to_candidate_out(c: SkillCandidate) -> SkillCandidateOut:
    evaluation = None
    if isinstance(c.evaluation, dict) and c.evaluation:
        evaluation = {
            "suite": str(c.evaluation.get("suite", "")),
            "before": float(c.evaluation.get("before", 0)),
            "after": float(c.evaluation.get("after", 0)),
            "sampleSize": int(c.evaluation.get("sampleSize", 0)),
        }
    return SkillCandidateOut(
        id=c.id,
        skillId=c.skill_id,
        kind=_v(c.kind),
        proposedVersion=c.proposed_version,
        summary=c.summary,
        proposedContent=c.proposed_content,
        evidenceTaskIds=list(c.evidence_task_ids or []),
        evaluation=evaluation,
        status=_v(c.status),
        createdAt=c.created_at,
    )


def _skill_tokens(text: str) -> set[str]:
    """轻量分词：拉丁/数字按词，CJK 按二字组（与 BM25 分词口径一致）。"""
    import re

    tokens: set[str] = set()
    for raw in re.findall(r"[a-zA-Z0-9]+|[\u4e00-\u9fff]+", text.lower()):
        if raw.isascii():
            tokens.add(raw)
        else:
            tokens.update(raw[i:i + 2] for i in range(len(raw) - 1))
            tokens.add(raw) if len(raw) == 1 else None
    return tokens


def _evaluate_content(content: str) -> float:
    """候选内容确定性结构评估（suite=structure-v1）。

    六个结构要素等权：适用场景/执行要点/注意事项三个必备节，
    加上步骤条目密度、代码或示例、长度充分性。输出 0~1。
    这是确定性可重复评估；LLM 语义评分待 GLM key（如实标注）。
    """
    if not content.strip():
        return 0.0
    score = 0.0
    for section in ("适用场景", "执行要点", "注意事项"):
        if section in content:
            score += 1 / 6
    bullets = sum(1 for line in content.splitlines() if line.strip().startswith(("-", "*", "1.", "2.", "3.")))
    if bullets >= 3:
        score += 1 / 6
    if ("```" in content) or ("示例" in content) or ("代码" in content):
        score += 1 / 6
    if len(content) >= 200:
        score += 1 / 6
    return round(min(score, 1.0), 4)


def _next_patch(version: str) -> str:
    parts = version.split(".")
    if len(parts) == 3 and parts[-1].isdigit():
        return f"{parts[0]}.{parts[1]}.{int(parts[2]) + 1}"
    return version + ".1"


class SkillService(BaseRepository):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session)

    # ------------------------------------------------------------------ 查询
    async def _with_metrics(self, skills: list[Skill]) -> list[SkillOut]:
        """One aggregate for a page. Association is not evidence of causal improvement."""
        if not skills:
            return []
        counts = await self.session.execute(
            select(Skill.id, func.count(AgentTask.id),
                   func.count().filter(AgentTask.status == TaskStatus.COMPLETED),
                   func.count().filter(AgentTask.status.in_((TaskStatus.COMPLETED, TaskStatus.FAILED))))
            .join(AgentTask, AgentTask.skill_ids.contains(func.jsonb_build_array(Skill.id)))
            .where(Skill.id.in_([s.id for s in skills])).group_by(Skill.id)
        )
        by_id = {sid: (total, round(done/finished, 4) if finished else 0.)
                 for sid, total, done, finished in counts}
        return [_to_skill_out(skill, *by_id.get(skill.id, (0, 0.))) for skill in skills]

    async def list_skills(
        self, *, q: str | None, category: str | None, status: str | None,
        page: int, size: int,
    ) -> SkillPage:
        stmt = select(Skill).order_by(Skill.updated_at.desc())
        if q:
            like = f"%{q}%"
            stmt = stmt.where(or_(Skill.name.ilike(like), Skill.description.ilike(like)))
        if category:
            stmt = stmt.where(Skill.category == category)
        if status:
            stmt = stmt.where(Skill.status == status)
        items, total = await self._paged(stmt, page, size)
        return SkillPage(items=await self._with_metrics(items),
                         total=total, page=page, size=size)

    async def get_skill(self, skill_id: str) -> SkillOut:
        skill = await self.session.get(Skill, skill_id)
        if skill is None:
            raise BizException(ErrorCode.NOT_FOUND, f"Skill 不存在: {skill_id}", status_code=404)
        return (await self._with_metrics([skill]))[0]

    async def list_versions(self, skill_id: str) -> SkillVersionListOut:
        await self._require_skill(skill_id)
        rows = list((await self.session.execute(
            select(SkillVersion).where(SkillVersion.skill_id == skill_id)
            .order_by(SkillVersion.created_at.desc(), SkillVersion.id.desc())
        )).scalars().all())
        return SkillVersionListOut(items=[_to_version_out(v) for v in rows])

    async def version_diff(self, skill_id: str, a: str, b: str) -> SkillVersionDiffOut:
        await self._require_skill(skill_id)
        rows = list((await self.session.execute(
            select(SkillVersion).where(SkillVersion.skill_id == skill_id)
        )).scalars().all())
        by_ver = {v.version: v for v in rows}
        va, vb = by_ver.get(a), by_ver.get(b)
        if va is None or vb is None:
            raise BizException(ErrorCode.NOT_FOUND, "版本不存在", status_code=404,
                               details={"missing": [x for x, y in ((a, va), (b, vb)) if y is None]})
        diff = list(difflib.unified_diff(
            va.content.splitlines(), vb.content.splitlines(),
            fromfile=f"{skill_id}@{a}", tofile=f"{skill_id}@{b}", lineterm=""))
        additions = sum(1 for l in diff if l.startswith("+") and not l.startswith("+++"))
        deletions = sum(1 for l in diff if l.startswith("-") and not l.startswith("---"))
        return SkillVersionDiffOut(
            skillId=skill_id, fromVersion=a, toVersion=b,
            files=[DiffFileOut(path=f"{skill_id}.md", additions=additions,
                               deletions=deletions, patch="\n".join(diff[:3000]))],
        )

    # ------------------------------------------------------------------ 技能发现（P2 自进化闭环：后续任务复用）
    async def discover_skills(self, title: str, description: str, limit: int = 3) -> list[Skill]:
        """按任务标题+描述对 active 技能做确定性关键词匹配（MVP）。

        匹配口径：任务 token 与技能 name/description/category token 的
        交集大小排序，交集为 0 不入选。显式 skillIds 永远优先于自动发现。
        """
        query = _skill_tokens(f"{title} {description}")
        if not query:
            return []
        rows = list((await self.session.execute(
            select(Skill).where(Skill.status == SkillStatus.ACTIVE)
        )).scalars().all())
        scored = []
        for s in rows:
            bag = _skill_tokens(f"{s.name} {s.description} {_v(s.category)}")
            overlap = len(query & bag)
            if overlap > 0:
                scored.append((overlap, s))
        scored.sort(key=lambda pair: (-pair[0], pair[1].id))
        return [s for _, s in scored[:limit]]

    async def discover_skill_ids(self, title: str, description: str, limit: int = 3) -> list[str]:
        return [s.id for s in await self.discover_skills(title, description, limit)]

    # ------------------------------------------------------------------ 回滚
    async def rollback(self, skill_id: str, target_version: str, reason: str | None) -> SkillOut:
        """回滚 = 以新版本号发布目标版本的内容（版本历史完整、可审计）。"""
        skill = await self._require_skill(skill_id, lock=True)
        rows = list((await self.session.execute(
            select(SkillVersion).where(SkillVersion.skill_id == skill_id)
        )).scalars().all())
        by_ver = {v.version: v for v in rows}
        target = by_ver.get(target_version)
        if target is None:
            raise BizException(ErrorCode.NOT_FOUND, f"目标版本不存在: {target_version}",
                               status_code=404)
        new_version = _next_patch(skill.current_version)
        if new_version in by_ver or len(new_version) > 20:
            raise BizException(ErrorCode.CONFLICT, "回滚版本号不可用", status_code=409)
        v = SkillVersion(
            skill_id=skill_id, version=new_version,
            # changelog 确定性以「回滚」开头：skill_events 以此派生 rolled_back 事件
            changelog=(f"回滚到 {target_version}" + (f"：{reason}" if reason else "")).strip(),
            content=target.content,
            source_type=SkillSource.MANUAL, source_ref_id=target.id,
        )
        skill.current_version = new_version
        skill.updated_at = datetime.now(timezone.utc)
        self.session.add(v)
        await self.session.flush()
        return (await self._with_metrics([skill]))[0]

    # ------------------------------------------------------------------ 候选与审核
    async def list_candidates(
        self, *, status: str | None, page: int, size: int,
    ) -> SkillCandidatePage:
        stmt = select(SkillCandidate).order_by(SkillCandidate.created_at.desc())
        if status:
            stmt = stmt.where(SkillCandidate.status == status)
        items, total = await self._paged(stmt, page, size)
        return SkillCandidatePage(items=[_to_candidate_out(c) for c in items],
                                  total=total, page=page, size=size)

    async def register(self, *, name, category, scenario, instructions, caution):
        from app.core.logging import redact
        content = (f"# {name}\n\n## 适用场景\n{scenario}\n\n## 执行要点\n{instructions}"
                   f"\n\n## 注意事项\n{caution}")
        if (not all(s.strip() for s in [name, scenario, instructions, caution])
                or len(instructions.strip()) < 10 or redact(content) != content):
            raise BizException(ErrorCode.VALIDATION_ERROR, "候选内容为空、过短或含凭据", status_code=422)
        candidate = SkillCandidate(kind=CandidateKind.CREATE, proposed_version="0.1.0",
            proposed_content=content, summary=scenario, evidence_task_ids=[],
            evaluation={"category": category.value, "suite": "structure-v1", "before": 0,
                        "checks": "registration-v1", "contentHash": digest(content),
                        "after": _evaluate_content(content), "sampleSize": 1},
            status=CandidateStatus.PENDING)
        self.session.add(candidate)
        await self.session.flush()
        return _to_candidate_out(candidate)

    async def _verify(self, candidate, *, lock=False):
        info = candidate.evaluation or {}
        trace = None
        if info.get("runId"):
            run = await self.session.get(AgentRun, info["runId"])
            if run is not None:
                trace = await Trace.load(self.session, run)
        skill = None
        version_ok = True
        if candidate.skill_id and candidate.status == CandidateStatus.PENDING:
            skill = await self._require_skill(candidate.skill_id, lock=lock)
            collision = await self.session.scalar(select(SkillVersion.id).where(
                SkillVersion.skill_id == skill.id, SkillVersion.version == candidate.proposed_version))
            version_ok = (not collision and skill.status == SkillStatus.ACTIVE
                          and info.get("baseVersion", skill.current_version) == skill.current_version)
        return checks(candidate, trace=trace, version_ok=version_ok), skill, trace

    async def candidate_checks(self, candidate_id: str) -> dict:
        candidate = await self.session.get(SkillCandidate, candidate_id)
        if not candidate:
            raise BizException(ErrorCode.NOT_FOUND, "候选不存在", status_code=404)
        result, _, _ = await self._verify(candidate)
        return result

    async def review_candidate(
        self, candidate_id: str, *, decision: str, comment: str | None, reviewer: str,
    ) -> SkillCandidateOut:
        """审核闸门（唯一发布路径）：

        - 仅 pending 可决策（终态不可逆，重复决策 409）；
        - approved → 立即发布：创建正式版本（proposed_version/content），
          skill.current_version 前移，evolutions+1；
        - rejected → 仅记录，不产生任何版本；
        - 未审核候选（pending）永远不会触碰正式版。
        """
        if decision not in ("approved", "rejected"):
            raise BizException(ErrorCode.VALIDATION_ERROR,
                               "decision 仅支持 approved / rejected", status_code=422)
        c = await self.session.get(SkillCandidate, candidate_id, with_for_update=True, populate_existing=True)
        if c is None:
            raise BizException(ErrorCode.NOT_FOUND, f"候选不存在: {candidate_id}", status_code=404)
        if c.status != CandidateStatus.PENDING:
            raise BizException(ErrorCode.CONFLICT,
                               f"候选已处于终态（{_v(c.status)}），不可重复审核",
                               status_code=409, details={"currentStatus": _v(c.status)})
        if decision == "approved":
            result, skill, trace = await self._verify(c, lock=True)
            if not result["passed"]:
                raise BizException(ErrorCode.CONFLICT, "候选检查未通过，请复核历史证据与基线版本",
                                   details=result, status_code=409)
            if c.skill_id is None:
                # CREATE 候选：批准即创建新技能（审核闸门不变：批准仍是唯一发布路径）。
                # 名称取候选内容首行标题；slug 确定性派生 + 唯一后缀。
                if _v(c.kind) != "create":
                    raise BizException(ErrorCode.CONFLICT,
                                       "候选缺 skill_id，无法发布", status_code=409)
                import re as _re
                import uuid as _uuid

                from app.core.enums import SkillCategory, SkillStatus

                name = next(
                    (l.lstrip("# ").strip() for l in c.proposed_content.splitlines()
                     if l.startswith("# ")), "未命名技能")[:120]
                base = _re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "-",
                               name.lower()).strip("-")[:80] or "skill"
                slug = f"{base}-{_uuid.uuid4().hex[:8]}"
                skill = Skill(
                    name=name, slug=slug, description=c.summary[:300],
                    category=SkillCategory((c.evaluation or {}).get("category", "other")), status=SkillStatus.ACTIVE,
                    current_version=c.proposed_version, evolutions=0,
                )
                self.session.add(skill)
                await self.session.flush()
                c.skill_id = skill.id
            v = SkillVersion(
                skill_id=c.skill_id, version=c.proposed_version,
                changelog=f"候选发布：{c.summary[:160]}" + (f"（{comment}）" if comment else ""),
                content=c.proposed_content,
                source_type=SkillSource.EVOLUTION, source_ref_id=c.id,
                eval_score=float(c.evaluation.get("after", 0)) if isinstance(c.evaluation, dict) else None,
            )
            self.session.add(v)
            skill.current_version = c.proposed_version
            skill.evolutions += 1
            skill.updated_at = datetime.now(timezone.utc)
            await self.session.flush()
            info = c.evaluation or {}
            if info.get("suite"):
                self.session.add(SkillEvaluation(
                    skill_id=c.skill_id, version_id=v.id, suite=info["suite"],
                    before_score=info.get("before", 0), after_score=info.get("after", 0),
                    sample_size=info.get("sampleSize", 0)))
            if trace is not None:
                base = await self.session.scalar(select(SkillVersion.content).where(
                    SkillVersion.skill_id == skill.id, SkillVersion.version == info.get("baseVersion")))
                before = trace.coverage(base or "")
                after = trace.coverage(c.proposed_content)
                self.session.add(SkillEvaluation(
                    skill_id=c.skill_id, version_id=v.id, suite="trace-replay-v1",
                    before_score=sum(before.values()) / len(before),
                    after_score=sum(after.values()) / len(after), sample_size=len(after)))
        c.status = CandidateStatus.APPROVED if decision == "approved" else CandidateStatus.REJECTED
        c.reviewed_by = reviewer
        c.reviewed_at = datetime.now(timezone.utc)
        await self.session.flush()
        return _to_candidate_out(c)

    async def propose_candidate_from_run(self, run_id: str) -> SkillCandidateOut:
        """从终态记录抽取经验。只允许修订该任务选用的技能，不重新猜测关联。"""
        run = await self.session.get(AgentRun, run_id)
        if run is None:
            raise BizException(ErrorCode.NOT_FOUND, f"Run 不存在: {run_id}", status_code=404)
        if run.status not in (TaskStatus.COMPLETED, TaskStatus.FAILED):
            raise BizException(ErrorCode.CONFLICT, "仅支持已完成或失败的运行", status_code=409)
        task = await self.session.get(AgentTask, run.task_id)
        if task is None:
            raise BizException(ErrorCode.NOT_FOUND, "任务不存在", status_code=404)
        trace = await Trace.load(self.session, run)
        summary = (f"任务「{one_line(task.title)}」执行反馈："
                   + (f"失败步骤：{'、'.join(trace.failed)}；" if trace.failed else "无失败步骤；")
                   + f"涉及工具：{'、'.join(trace.tools) or '无'}")
        proposed_content = trace.guidance(task)
        pinned = await self.session.scalar(select(AgentExecutionLog.payload).where(
            AgentExecutionLog.run_id == run.id, AgentExecutionLog.event_type == "skill.context")
            .order_by(AgentExecutionLog.seq).limit(1))
        versions = {s["id"]: s["version"] for s in (pinned or {}).get("skills", [])}
        skill = None
        for sid in (list(versions) if pinned is not None else task.skill_ids or []):
            active = await self.session.get(Skill, sid)
            if active and active.status == SkillStatus.ACTIVE:
                skill = active
                break
        evaluation = {"suite": "structure-v1", "before": 0., "after": _evaluate_content(proposed_content),
                      "sampleSize": 1, "checks": "trace-replay-v1", "runId": run.id,
                      "traceHash": trace.fingerprint, "contentHash": digest(proposed_content)}
        kind, proposed_version = CandidateKind.CREATE, "0.1.0"
        if skill:
            base = versions.get(skill.id, skill.current_version)
            content = await self.session.scalar(select(SkillVersion.content).where(
                SkillVersion.skill_id == skill.id, SkillVersion.version == base))
            evaluation.update(baseVersion=base, before=_evaluate_content(content or ""))
            kind, proposed_version = CandidateKind.REVISE, _next_patch(base)
        c = SkillCandidate(
            skill_id=skill.id if skill is not None else None,
            kind=kind,
            proposed_version=proposed_version,
            summary=summary[:500],
            proposed_content=proposed_content,
            evidence_task_ids=[task.id],
            evaluation=evaluation,
            status=CandidateStatus.PENDING,
        )
        self.session.add(c)
        await self.session.flush()
        return _to_candidate_out(c)

    # ------------------------------------------------------------------ 事件/评估/用量
    async def skill_events(self, skill_id: str | None, limit: int = 20) -> SkillEventListOut:
        stmt = select(SkillCandidate).order_by(SkillCandidate.created_at.desc()).limit(limit)
        if skill_id:
            stmt = stmt.where(SkillCandidate.skill_id == skill_id)
        candidates = list((await self.session.execute(stmt)).scalars().all())
        vstmt = select(SkillVersion).order_by(SkillVersion.created_at.desc()).limit(limit)
        if skill_id:
            vstmt = vstmt.where(SkillVersion.skill_id == skill_id)
        versions = list((await self.session.execute(vstmt)).scalars().all())
        items: list[tuple[datetime, SkillEventOut]] = []
        for v in versions:
            rolled = v.changelog.startswith("回滚")
            items.append((v.created_at, SkillEventOut(
                id=v.id, skillId=v.skill_id,
                type="rolled_back" if rolled else "created",
                message=v.changelog[:200] or f"{v.version} 发布",
                createdAt=v.created_at)))
        for c in candidates:
            items.append((c.created_at, SkillEventOut(
                id=c.id, skillId=c.skill_id, type="proposed",
                message=f"候选（{_v(c.kind)}）：{c.summary[:160]}",
                createdAt=c.created_at)))
            if c.reviewed_at and c.status != CandidateStatus.PENDING:
                items.append((c.reviewed_at, SkillEventOut(
                    id=c.id + "-review", skillId=c.skill_id, type=_v(c.status),
                    message=f"{c.reviewed_by or '审核人'} · {c.summary[:160]}", createdAt=c.reviewed_at)))
        items.sort(key=lambda x: x[0], reverse=True)
        return SkillEventListOut(items=[e for _, e in items[:limit]])

    async def list_evaluations(self, skill_id: str) -> SkillEvaluationListOut:
        await self._require_skill(skill_id)
        rows = list((await self.session.execute(
            select(SkillEvaluation).where(SkillEvaluation.skill_id == skill_id)
            .order_by(SkillEvaluation.created_at.desc())
        )).scalars().all())
        from app.schemas.skills import SkillEvaluationListOut, SkillEvaluationOut

        return SkillEvaluationListOut(items=[SkillEvaluationOut(
            id=e.id, skillId=e.skill_id, versionId=e.version_id,
            suite=e.suite, before=float(e.before_score), after=float(e.after_score),
            sampleSize=e.sample_size, createdAt=e.created_at,
        ) for e in rows])

    async def list_usages(self, skill_id: str, cursor: str | None, limit: int = 50):
        await self._require_skill(skill_id)
        # agent_tasks.skill_ids 为 JSONB 数组：@> 包含查询
        from sqlalchemy import text as sa_text

        stmt = select(AgentTask).where(
            sa_text("agent_tasks.skill_ids @> CAST(:pat AS jsonb)").bindparams(
                pat=json.dumps([skill_id]))
        ).order_by(AgentTask.created_at.desc(), AgentTask.id.desc())
        if cursor:
            stmt = stmt.where(AgentTask.id < cursor)
        rows = list((await self.session.execute(stmt.limit(limit))).scalars().all())
        from app.schemas.skills import SkillUsageItemOut, SkillUsageListOut

        return SkillUsageListOut(items=[SkillUsageItemOut(
            taskId=t.id, title=t.title, status=_v(t.status), createdAt=t.created_at,
        ) for t in rows])

    # ------------------------------------------------------------------ 内部
    async def _require_skill(self, skill_id: str, *, lock: bool = False) -> Skill:
        skill = await self.session.get(Skill, skill_id, with_for_update=lock, populate_existing=lock)
        if skill is None:
            raise BizException(ErrorCode.NOT_FOUND, f"Skill 不存在: {skill_id}", status_code=404)
        return skill
