"""结构化日志（docs/08 §2 core）。

- dev：人类可读控制台格式
- prod：单行 JSON（便于采集）
- 敏感值过滤器：任何包含 GLM_API_KEY= / MASTER_KEY= 明文的行一律打码（额外检查 #7）
"""

from __future__ import annotations

import json
import logging
import re
import sys

from app.core.config import Settings

_SENSITIVE_PATTERN = re.compile(
    r"""(?i)(?<![\w-])([\w-]*(?:api[_-]?key|master_key|authorization|password|secret|access_token)["']?\s*[=:]\s*["']?)(?:bearer\s+)?[^\s,&"']+"""
)


def redact(value):
    if isinstance(value, dict):
        return {k: "***" if re.search(r"(?i)(api[_-]?key|master_key|authorization|password|secret|access_token)$", k)
                else redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        value = re.sub(r"(://)[^/\s@]+@", r"\1***@", value)
        return _SENSITIVE_PATTERN.sub(r"\1***", value)
    return value


class SafeFormatter(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))


class SensitiveFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            original = record.getMessage()
            if original != redact(original):
                # 仅在命中敏感模式时改写，并清空 args，
                # 避免「已格式化 msg + 残留 args」导致二次取值时 % 格式化错乱
                record.msg = redact(original)
                record.args = None
        except Exception:  # noqa: BLE001 - 过滤器绝不能影响业务
            pass
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(settings: Settings) -> None:
    root = logging.getLogger()
    root.setLevel(settings.LOG_LEVEL.upper())
    root.handlers.clear()

    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(SensitiveFilter())
    if settings.is_dev:
        handler.setFormatter(
            SafeFormatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s", "%H:%M:%S")
        )
    else:
        handler.setFormatter(JsonFormatter())
    root.addHandler(handler)

    # 收敛第三方噪音
    for noisy in ("uvicorn.access", "sqlalchemy.engine.Engine"):
        logging.getLogger(noisy).setLevel(logging.WARNING if not settings.DB_ECHO else logging.INFO)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
