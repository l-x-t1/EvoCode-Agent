"""LLM 客户端（B3）：GLM open.bigmodel.cn OpenAI 兼容协议真实实现。

- 真实 HTTP 调用（httpx.AsyncClient），无任何模拟返回值；
- GLM_API_KEY 只从环境变量读取（SensitiveStr），不入日志；
- 未配置 key 时不假装可用：调用即抛 model_unavailable（BizException）；
- 测试策略：状态机单测注入 FakeLLM（见 tests/test_orchestrator.py），
  本模块的协议行为用 httpx.MockTransport 做契约测试（tests/test_llm_client.py），
  真实 API 冒烟在密钥配置后执行（当前记录为未完成项）。
"""

from __future__ import annotations

import asyncio
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.core.config import get_settings
from app.core.exceptions import BizException
from app.core.logging import get_logger
from app.core.response import ErrorCode

logger = get_logger(__name__)


@dataclass
class LLMMessage:
    role: str  # system | user | assistant
    content: str | list[dict]


@dataclass
class LLMResponse:
    content: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    raw: dict = field(default_factory=dict, repr=False)
    attempts: int = 1
    usage_reported: bool = False
    http_status: int | None = None
    request_id: str | None = None


class BaseLLMClient(ABC):
    """Provider 抽象：换模型服务商只换实现（B6 Embedding Provider 同思路）。"""

    @abstractmethod
    async def chat(
        self,
        messages: list[LLMMessage],
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse: ...


def extract_json_block(text: str) -> dict[str, Any]:
    """从模型输出提取 JSON 对象：从首个左花括号解码，兼容围栏和代码字符串中的括号。"""
    import json
    import re
    fence = re.search(r"```(?:json)?\s*(?=\{)", text, re.IGNORECASE)
    starts = ([fence.end()] if fence else []) + [text.find("{")]
    for start in starts:
        if start < 0:
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[start:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    # Never include generated code, credentials or prompts in a parse error.
    raise ValueError("模型输出不是合法 JSON 对象")


class GLMClient(BaseLLMClient):
    """open.bigmodel.cn /chat/completions（OpenAI 兼容）。"""
    _local = False

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: int | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        settings = get_settings()
        self._api_key = api_key if api_key is not None else str(settings.GLM_API_KEY)
        self._base_url = (base_url or settings.GLM_BASE_URL).rstrip("/")
        self._timeout = timeout or settings.LLM_TIMEOUT_SECONDS
        self._max_retries = settings.LLM_MAX_RETRIES
        self._transport = transport  # 仅测试注入（MockTransport）

    @property
    def configured(self) -> bool:
        return bool(self._api_key.strip())

    @property
    def provider(self) -> str:
        return "glm" if self._transport is None else "injected"

    def _ensure_configured(self) -> None:
        if not self.configured:
            raise BizException(
                ErrorCode.MODEL_UNAVAILABLE,
                "GLM_API_KEY 未配置，无法调用真实模型（请在 backend/.env 配置后重启）",
                status_code=503,
            )

    async def chat(
        self,
        messages: list[LLMMessage],
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        schema: dict | None = None,
    ) -> LLMResponse:
        self._ensure_configured()
        settings = get_settings()
        payload = {
            "model": model or (settings.LOCAL_MODEL if self._local else settings.GLM_MODEL),
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": settings.LLM_TEMPERATURE if temperature is None else temperature,
            "max_tokens": max_tokens or settings.LLM_MAX_TOKENS,
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        if self._local:
            del headers["Authorization"]
            if temperature is None:
                payload["temperature"] = 0
            if schema is not None:
                payload["response_format"] = {"type": "json_schema",
                    "json_schema": {"name": "decision", "strict": True, "schema": schema}}
            elif messages and messages[0].role == "system" and "JSON" in messages[0].content:
                payload["response_format"] = {"type": "json_object"}
        start = time.perf_counter()
        def failure(kind, message, status=502):
            details = {"category": kind, "attempts": attempt, "httpStatus": http_status,
                       "latencyMs": int((time.perf_counter() - start) * 1000)}
            return BizException(ErrorCode.RATE_LIMITED if status == 429 else ErrorCode.MODEL_UNAVAILABLE,
                                message, status_code=status, details=details)

        attempt = 0
        http_status = None
        try:
            url = httpx.URL(self._base_url)
            if not url.host or url.userinfo or url.query or url.fragment:
                raise ValueError
            if self._local:
                if url.scheme != "http" or url.host not in {"127.0.0.1", "::1"}:
                    raise ValueError
            elif url.scheme != "https":
                raise ValueError
        except (httpx.InvalidURL, ValueError):
            if self._local:
                raise failure("configuration", "本地服务只允许 HTTP 回环地址") from None
            raise failure("configuration", "GLM_BASE_URL 必须为无凭据的 HTTPS 地址") from None

        async with httpx.AsyncClient(base_url=url, timeout=self._timeout, transport=self._transport,
                                     trust_env=not self._local) as client:
            for attempt in range(1, self._max_retries + 2):
                http_status = None
                delay = 0.25 * 2 ** (attempt - 1)
                try:
                    async with asyncio.timeout(self._timeout):
                        resp = await client.post("/chat/completions", json=payload, headers=headers)
                except (httpx.TimeoutException, TimeoutError):
                    error = failure("timeout", "模型调用超时", 504)
                except httpx.TransportError:
                    error = failure("network", "模型服务不可达", 503)
                except (httpx.HTTPError, UnicodeError, ValueError):
                    raise failure("request", "模型请求无效") from None
                else:
                    http_status = resp.status_code
                    if resp.is_success:
                        break
                    if http_status in (401, 403):
                        raise failure("auth", "模型鉴权失败（检查 GLM_API_KEY）")
                    if http_status == 429:
                        error = failure("rate_limit", "模型限流", 429)
                    elif http_status in (408, 500, 502, 503, 504):
                        error = failure("upstream", f"模型服务异常 {http_status}")
                    else:
                        raise failure("request", f"模型返回异常状态 {http_status}")
                    wait = resp.headers.get("Retry-After", "").strip()
                    if wait:
                        if not wait.isascii() or not wait.isdigit() or len(wait) > 2 or int(wait) > 10:
                            raise error
                        delay = max(delay, int(wait))
                if attempt > self._max_retries:
                    raise error
                logger.warning("LLM retry attempt=%d category=%s", attempt, error.details["category"])
                await asyncio.sleep(delay)

        latency = int((time.perf_counter() - start) * 1000)
        try:
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            usage = data.get("usage") or {}
            name = data.get("model") or payload["model"]
            if (not isinstance(content, str) or not content.strip() or not isinstance(usage, dict)
                    or not isinstance(name, str) or len(name) > 40):
                raise ValueError
            counts = [usage.get(k, 0) for k in ("prompt_tokens", "completion_tokens")]
            if any(type(v) is not int or not 0 <= v < 2**31 for v in counts):
                raise ValueError
            request_id = data.get("id")
            out = LLMResponse(
                content=content, model=name, prompt_tokens=counts[0], completion_tokens=counts[1],
                latency_ms=latency, raw=data, attempts=attempt, http_status=http_status,
                usage_reported="prompt_tokens" in usage and "completion_tokens" in usage,
                request_id=request_id[:120] if isinstance(request_id, str) else None,
            )
        except (KeyError, IndexError, TypeError, ValueError):
            raise failure("response", "模型响应格式异常或无有效内容") from None
        logger.info("LLM response HTTP=%d attempts=%d latency=%dms usage=%s",
                    http_status, attempt, latency, out.usage_reported)
        return out


class LocalClient(GLMClient):
    """本地兼容服务，禁止携带云端凭据。"""
    _local = True

    def __init__(self, *, transport=None, base_url=None, timeout=None):
        super().__init__(api_key="", base_url=base_url or get_settings().LOCAL_BASE_URL,
                         timeout=timeout, transport=transport)

    @property
    def configured(self):
        return bool(get_settings().LOCAL_MODEL.strip())

    @property
    def provider(self):
        return "local" if self._transport is None else "injected"


def get_llm_client() -> GLMClient:
    return LocalClient() if get_settings().LLM_PROVIDER == "local" else GLMClient()
