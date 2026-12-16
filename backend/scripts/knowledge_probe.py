"""Exercise optional real services in separate passes; no user corpus or production database."""
import argparse
import asyncio
from dataclasses import asdict
from hashlib import sha256
import json
import re
import os
from pathlib import Path
import time
from uuid import uuid4

from scripts.chart_probe import chart

async def vision(dest):
    from app.multimodal.vision import get_vision_client
    client = get_vision_client()
    image = chart()
    (dest / image.filename).write_bytes(image.data)
    start = time.monotonic()
    ocr = await client.ocr(image)
    elapsed = round((time.monotonic()-start)*1000)
    description = await client.understand(image)
    question = "Which region has higher sales? Give its name and value."
    answer = await client.chart_qa(image, question)
    result = {"ocr":asdict(ocr), "ocrMs":elapsed, "vision":asdict(description), "question":question,
              "chart":asdict(answer), "sha256":sha256(image.data).hexdigest()}
    print(ocr.text, description.description, answer.answer, answer.values, flush=True)
    assert_ocr = all(token in ocr.text for token in ["North", "42", "South", "25"])
    pairs = {(p.get("label"),str(p.get("value"))) for p in answer.values}
    result["checks"] = {"ocr":assert_ocr,
                        "scene":any(s in description.description.lower() for s in ("bar", "条形", "柱状", "柱形")),
                        "values":{("North","42"),("South","25")} == pairs,
                        "qa":"North" in answer.answer and "42" in answer.answer
                             and set(re.findall(r"-?\d+(?:\.\d+)?", answer.answer)) <= {"42", "25"}}
    return result


async def retrieval(dest, answer=False):
    from app.rag.service import RagService
    from app.rag.store import FileVectorStore
    from app.llm.client import get_llm_client
    service = RagService(store=FileVectorStore(dest / "rag"))
    docs = {"warehouse.md":"# 仓储\n\n库存清点周期为每 17 天一次，负责人是物资组。",
            "manual.txt":"客服工单应在 96 小时内归档。"}
    for name, text in docs.items():
        await service.import_document(name, text.encode("utf8"))
    query = "库存清点周期是多少天？"
    hits = await service.search(query, top_k=2)
    result = {"store": service.stats(), "docs":docs, "query":query, "hits":[asdict(h) for h in hits]}
    if answer:
        positive = await service.answer(query, top_k=2)
        negative = await service.answer("Xenon supernova astrophysics?", top_k=2)
        result.update(provider=get_llm_client().provider, positive=asdict(positive), negative=asdict(negative))
        result["checks"] = {"cited":positive.mode == "llm" and "17" in (positive.answer or "")
                            and any(c.doc_id=="warehouse" and service.store.get(c.chunk_id)
                                    and f"[{c.n}]" in positive.answer for c in positive.citations),
                            "refused":negative.mode=="refusal" and negative.answer is None}
        print(positive.mode, positive.answer, negative.mode)
    else:
        from app.multimodal.vision import LocalVisionClient
        ocr = await LocalVisionClient().ocr(chart())
        await service.import_document("sales.ocr.md", ocr.text.encode())
        indexed = await service.search("North 42", top_k=1)
        result["imageHits"] = [asdict(h) for h in indexed]
        vectors = await service.provider.embed_texts(["how often do we count stock"])
        ranked = await service.store.vector_search(vectors[0], top_k=3)
        result["crossLanguageRanks"] = [(c.doc_id, float(score)) for c, score in ranked]
        result["checks"] = {"semantic": ranked[0][0].doc_id=="warehouse",
                            "hybrid":hits[0].doc_id=="warehouse", "ocr":indexed[0].doc_id=="sales.ocr"}
        print(result["store"], result["crossLanguageRanks"])
    return result


async def main(mode):
    dest = Path("data") / ("probe_" + uuid4().hex[:10])
    dest.mkdir(parents=True)
    print("Evidence", dest, flush=True)
    os.environ.update(LLM_PROVIDER="local", OCR_PROVIDER="local_vl", MULTIMODAL_TIMEOUT_SECONDS="150",
                      EMBEDDING_PROVIDER="local" if mode=="embed" else "hashing")
    from app.core.config import get_settings
    get_settings.cache_clear()
    result = await (vision(dest) if mode=="vision" else retrieval(dest, mode=="answer"))
    (dest / (mode+".json")).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    print(result["checks"])
    return 0 if all(result["checks"].values()) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["vision", "embed", "answer"])
    raise SystemExit(asyncio.run(main(parser.parse_args().mode)))
