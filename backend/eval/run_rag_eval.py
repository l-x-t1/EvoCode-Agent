"""RAG Golden Dataset 评测入口（P3）。

用法（backend 目录下）：
    .venv\\Scripts\\python.exe -m eval.run_rag_eval [--k 5]

产出：backend/eval/report_rag.md（真实检索链路指标，可重复）。
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from app.core.config import get_settings
from app.rag.eval import run_eval

REPORT_PATH = Path(__file__).resolve().parent / "report_rag.md"


async def main() -> int:
    parser = argparse.ArgumentParser(description="RAG Golden Dataset 评测")
    parser.add_argument("--k", type=int, default=None, help="top-k（默认取 RAG_TOPK 配置）")
    args = parser.parse_args()
    report = await run_eval(top_k=args.k)
    md = report.to_markdown()
    REPORT_PATH.write_text(md, encoding="utf-8")
    print(md)
    print(f"\n报告已写入: {REPORT_PATH}")
    _ = get_settings()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
