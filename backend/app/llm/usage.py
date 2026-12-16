"""Per-request metering shared by orchestration and context compression."""
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.llm.client import LLMResponse
from app.models.misc import ModelUsage
from app.models.task import AgentRun


async def account(session: AsyncSession, run: AgentRun, resp: LLMResponse) -> float | None:
    rates = get_settings().MODEL_PRICES.get(resp.model)
    cost = None
    if rates and resp.usage_reported and min(rates) >= 0:
        cost = round((resp.prompt_tokens * rates[0] + resp.completion_tokens * rates[1]) / 1_000_000, 6)
    session.add(ModelUsage(
        cost=cost, run_id=run.id, task_id=run.task_id, model=resp.model,
        prompt_tokens=resp.prompt_tokens, completion_tokens=resp.completion_tokens,
        latency_ms=resp.latency_ms,
    ))
    run.tokens_in += resp.prompt_tokens
    run.tokens_out += resp.completion_tokens
    return cost
