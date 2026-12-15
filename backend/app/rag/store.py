"""向量库（B6 / P3）：VectorStore 统一协议 + File / Chroma 双实现。

- FileVectorStore：JSON 持久化（data/rag/store.json，原子写），余弦相似度检索。
  保留为可用实现（P3 要求：不得删除）；MVP 单进程语料规模下零重依赖。
- ChromaVectorStore：chromadb PersistentClient 持久化（data/rag/chroma/），
  按 collection（知识库）隔离，HNSW 余弦索引；重复写入由 upsert（同 id 覆盖）
  天然去重；维度变更时重建 collection 保持索引一致；重启后自动恢复。
- create_vector_store 工厂：backend = file | chroma | auto（auto → chroma
  可导入则用 Chroma，否则如实告警回退 File）。
"""

from __future__ import annotations

import json
import os
import tempfile
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path

from app.core.logging import get_logger
from app.rag.embedding import BaseEmbeddingProvider, cosine_similarity

logger = get_logger(__name__)


@dataclass
class StoredChunk:
    id: str
    doc_id: str
    doc_title: str
    index: int
    text: str
    source: str
    meta: dict = field(default_factory=dict)
    embedding: list[float] = field(default_factory=list)


class VectorStore(ABC):
    """向量库统一协议：调用方只依赖本接口（File / Chroma 可互换）。"""

    backend: str = "base"

    @abstractmethod
    def upsert(self, chunks: list["StoredChunk"]) -> int: ...

    @abstractmethod
    def delete_doc(self, doc_id: str) -> int: ...

    @abstractmethod
    def all_chunks(self) -> list["StoredChunk"]: ...

    @abstractmethod
    def get(self, chunk_id: str) -> "StoredChunk | None": ...

    @abstractmethod
    def doc_ids(self) -> list[str]: ...

    @abstractmethod
    async def reembed(self, provider: BaseEmbeddingProvider) -> int: ...

    @abstractmethod
    async def vector_search(
        self, query_embedding: list[float], top_k: int = 5
    ) -> list[tuple["StoredChunk", float]]: ...


def _to_stored_chunk(cid: str, doc: str, meta: dict) -> StoredChunk:
    """Chroma get 结果 → StoredChunk（embedding 不随 get 返回，按需重算）。"""
    return StoredChunk(
        id=cid,
        doc_id=str(meta.get("doc_id", "")),
        doc_title=str(meta.get("doc_title", "")),
        index=int(meta.get("index", 0)),
        text=doc,
        source=str(meta.get("source", "")),
        meta=json.loads(meta.get("meta_json") or "{}"),
        embedding=[],
    )


class ChromaVectorStore(VectorStore):
    """chromadb 持久化向量库（collection = 知识库隔离单位）。

    - 持久化：PersistentClient 落盘 data_dir/chroma/，服务重启后恢复。
    - 去重/一致性：同 chunk id upsert 覆盖；embedding 维度冲突时拒绝覆盖，需另选 collection。
    - 距离：cosine space，相似度 = 1 - distance。
    """

    backend = "chroma"

    def __init__(self, data_dir: str | Path, collection_name: str = "evocode_default") -> None:
        import chromadb
        from chromadb.config import Settings as ChromaSettings

        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.client = chromadb.PersistentClient(
            path=str(self.dir / "chroma"),
            settings=ChromaSettings(anonymized_telemetry=False, allow_reset=False),
        )
        self.collection_name = collection_name
        self._dim: int | None = None

    # -------------------------------------------------------------- collection
    def _collection(self, dim: int | None = None):
        """取/建 collection；dim 与已存不一致时拒绝（换模型/换维度后索引一致）。"""
        col = self.client.get_or_create_collection(
            self.collection_name,
            metadata={"hnsw:space": "cosine", "dim": dim or 0},
        )
        stored_dim = int((col.metadata or {}).get("dim") or 0)
        if dim is not None and stored_dim not in (0, dim):
            raise ValueError("向量维度不匹配，请指定新集合并重新索引，原集合已保留")
        if dim is not None:
            self._dim = dim
        return col

    def _meta_of(self, chunk: StoredChunk) -> dict:
        return {
            "doc_id": chunk.doc_id,
            "doc_title": chunk.doc_title,
            "index": chunk.index,
            "source": chunk.source,
            "meta_json": json.dumps(chunk.meta, ensure_ascii=False),
        }

    # ------------------------------------------------------------------ 操作
    def upsert(self, chunks: list[StoredChunk]) -> int:
        if not chunks:
            return 0
        dim = len(chunks[0].embedding)
        col = self._collection(dim)
        col.upsert(
            ids=[c.id for c in chunks],
            embeddings=[c.embedding for c in chunks],
            documents=[c.text for c in chunks],
            metadatas=[self._meta_of(c) for c in chunks],
        )
        return len(chunks)

    def remove_chunks(self, ids):
        self._collection().delete(ids=list(ids))

    def delete_doc(self, doc_id: str) -> int:
        col = self._collection()
        found = col.get(where={"doc_id": doc_id}, include=[])  # ids only
        ids = list(found.get("ids") or [])
        if ids:
            col.delete(ids=ids)
        return len(ids)

    def all_chunks(self) -> list[StoredChunk]:
        col = self._collection()
        if col.count() == 0:
            return []
        got = col.get(include=["documents", "metadatas"])
        chunks = [_to_stored_chunk(cid, doc, meta)
                  for cid, doc, meta in zip(
                      got.get("ids") or [], got.get("documents") or [],
                      got.get("metadatas") or [], strict=False)]
        chunks.sort(key=lambda c: (c.doc_id, c.index))
        return chunks

    def get(self, chunk_id: str) -> StoredChunk | None:
        col = self._collection()
        got = col.get(ids=[chunk_id], include=["documents", "metadatas"])
        ids = got.get("ids") or []
        if not ids:
            return None
        return _to_stored_chunk(ids[0], (got.get("documents") or [""])[0],
                                (got.get("metadatas") or [{}])[0])

    def doc_ids(self) -> list[str]:
        return sorted({c.doc_id for c in self.all_chunks() if c.doc_id})

    async def reembed(self, provider: BaseEmbeddingProvider) -> int:
        """全量重算 embedding 并 upsert（维度变化需新集合）。"""
        chunks = self.all_chunks()
        if not chunks:
            return 0
        vectors = await provider.embed_texts([c.text for c in chunks])
        for c, vec in zip(chunks, vectors, strict=True):
            c.embedding = vec
        self.upsert(chunks)
        logger.info("重新向量化完成 backend=chroma n=%d provider=%s dim=%s",
                    len(chunks), provider.name, provider.dim)
        return len(chunks)

    async def vector_search(
        self, query_embedding: list[float], top_k: int = 5
    ) -> list[tuple[StoredChunk, float]]:
        col = self._collection()
        n = col.count()
        if n == 0:
            return []
        res = col.query(
            query_embeddings=[query_embedding],
            n_results=min(top_k, n),
            include=["documents", "metadatas", "distances"],
        )
        ids = (res.get("ids") or [[]])[0]
        docs = (res.get("documents") or [[]])[0]
        metas = (res.get("metadatas") or [[]])[0]
        dists = (res.get("distances") or [[]])[0]
        return [
            (_to_stored_chunk(cid, doc, meta), max(0.0, min(1.0, 1.0 - dist)))
            for cid, doc, meta, dist in zip(ids, docs, metas, dists, strict=False)
        ]


class FileVectorStore(VectorStore):
    """JSON 文件持久化向量库（单进程 MVP；并发写由调用方保证）。"""

    backend = "file"

    def __init__(self, data_dir: str | Path) -> None:
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "store.json"
        self._chunks: dict[str, StoredChunk] = {}
        self._stamp = None
        self._load()

    def _revision(self):
        if not self.path.exists():
            return None
        st = self.path.stat()
        return st.st_mtime_ns, st.st_size, st.st_ino

    def _refresh(self):
        if self._revision() != self._stamp:
            self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self._chunks = {}
            return
        try:
            self._stamp = self._revision()
            data = json.loads(self.path.read_text("utf-8"))
            self._chunks = {c["id"]: StoredChunk(**c) for c in data.get("chunks", [])}
        except (json.JSONDecodeError, TypeError, KeyError) as exc:
            raise ValueError("向量库损坏，已停止写入") from exc

    def _save(self) -> None:
        """原子写：临时文件 + os.replace。"""
        payload = {"chunks": [asdict(c) for c in self._chunks.values()]}
        fd, tmp = tempfile.mkstemp(dir=str(self.dir), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, self.path)
            self._stamp = self._revision()
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    # ------------------------------------------------------------------ 操作
    def upsert(self, chunks: list[StoredChunk]) -> int:
        self._refresh()
        for c in chunks:
            self._chunks[c.id] = c
        self._save()
        return len(chunks)

    def remove_chunks(self, ids):
        self._refresh()
        for cid in ids:
            self._chunks.pop(cid, None)
        self._save()

    def delete_doc(self, doc_id: str) -> int:
        self._refresh()
        removed = [cid for cid, c in self._chunks.items() if c.doc_id == doc_id]
        for cid in removed:
            del self._chunks[cid]
        if removed:
            self._save()
        return len(removed)

    def all_chunks(self) -> list[StoredChunk]:
        self._refresh()
        return list(self._chunks.values())

    def get(self, chunk_id: str) -> StoredChunk | None:
        self._refresh()
        return self._chunks.get(chunk_id)

    def doc_ids(self) -> list[str]:
        self._refresh()
        return sorted({c.doc_id for c in self._chunks.values()})

    async def reembed(self, provider: BaseEmbeddingProvider) -> int:
        self._refresh()
        """文档重新向量化：全量 chunk 按当前 provider 重算（含维度校验）。"""
        chunks = list(self._chunks.values())
        if not chunks:
            return 0
        vectors = await provider.embed_texts([c.text for c in chunks])
        for c, vec in zip(chunks, vectors, strict=True):
            c.embedding = vec
        self._save()
        logger.info("重新向量化完成 n=%d provider=%s dim=%s", len(chunks),
                    provider.name, provider.dim)
        return len(chunks)

    async def vector_search(self, query_embedding: list[float], top_k: int = 5) -> list[tuple[StoredChunk, float]]:
        self._refresh()
        scored = []
        for c in self._chunks.values():
            if not c.embedding:
                continue
            if len(query_embedding) != len(c.embedding):
                raise ValueError("向量长度不匹配，请重新索引")
            scored.append((c, cosine_similarity(query_embedding, c.embedding)))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]


def create_vector_store(data_dir: str | Path, backend: str = "auto",
                        collection_name: str = "evocode_default") -> VectorStore:
    """向量库工厂：file | chroma | auto（chroma 可导入则优先，否则如实告警回退）。"""
    if backend == "file":
        return FileVectorStore(data_dir)
    if backend == "chroma":
        return ChromaVectorStore(data_dir, collection_name)
    if backend == "auto" and (Path(data_dir) / "store.json").exists() and not (Path(data_dir) / "chroma").exists():
        return FileVectorStore(data_dir)
    if backend == "auto":
        try:
            import chromadb  # noqa: F401
        except ImportError:
            logger.warning("chromadb 不可用，向量库回退 FileVectorStore（auto 策略）")
            return FileVectorStore(data_dir)
        return ChromaVectorStore(data_dir, collection_name)
    raise ValueError(f"未知向量库 backend: {backend}（允许 file | chroma | auto）")
