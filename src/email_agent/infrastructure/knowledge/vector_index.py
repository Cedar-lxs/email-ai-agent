"""SQLite 增量知识向量索引。"""

import array
import json
import math
import sqlite3
from datetime import datetime
from pathlib import Path

from email_agent.domain.models import KnowledgeChunk

_FLOAT_BYTES = array.array("f").itemsize  # 本机每个单精度数占用的字节数，用于检查向量存储长度。


class SQLiteVectorIndex:
    """按知识片段保存向量和生成参数，支持增量更新及相似度查询。"""

    def __init__(self, path, embedding_client):
        """打开向量库并确保片段表、元数据表和索引已就绪。"""
        self.path = Path(path)  # 存放向量和同步记录的 SQLite 文件
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.embedding_client = embedding_client  # 提供当前模型标识、维度和批量向量计算
        # 向量索引独立连接，使用 WAL 允许读写并行
        self.conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS vectors (
                chunk_id TEXT PRIMARY KEY, content_hash TEXT NOT NULL,
                source TEXT NOT NULL, section TEXT NOT NULL, content TEXT NOT NULL,
                identifiers_json TEXT NOT NULL, metadata_json TEXT NOT NULL,
                model TEXT NOT NULL, dimensions INTEGER NOT NULL,
                vector BLOB NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_vectors_hash ON vectors(content_hash, model);
            CREATE TABLE IF NOT EXISTS index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        self.conn.commit()

    def sync(self, chunks: list[KnowledgeChunk]) -> dict:
        """补算缺失或失效的向量，清除已移除片段，并返回新增计算、复用和删除数量。"""
        model = self.embedding_client.model
        dimensions = getattr(self.embedding_client, "dimensions", None)
        existing = {
            row["chunk_id"]: row
            for row in self.conn.execute(
                "SELECT chunk_id, content_hash, model, dimensions, length(vector) AS size FROM vectors"
            )
        }
        pending = [
            chunk
            for chunk in chunks
            if chunk.chunk_id not in existing
            or existing[chunk.chunk_id]["content_hash"] != chunk.content_hash
            or existing[chunk.chunk_id]["model"] != model
            or (dimensions and existing[chunk.chunk_id]["dimensions"] != dimensions)
            or existing[chunk.chunk_id]["size"] != existing[chunk.chunk_id]["dimensions"] * _FLOAT_BYTES
        ]
        # 先完成全部向量请求再修改数据库。服务调用失败时，原有向量和待删除记录均保留。
        vectors = self.embedding_client.embed([self._embedding_text(chunk) for chunk in pending])
        keep = {chunk.chunk_id for chunk in chunks}
        with self.conn:
            for chunk, vector in zip(pending, vectors):
                packed = array.array("f", vector).tobytes()
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO vectors
                        (chunk_id, content_hash, source, section, content, identifiers_json,
                         metadata_json, model, dimensions, vector, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        chunk.chunk_id,
                        chunk.content_hash,
                        chunk.source,
                        chunk.section,
                        chunk.content,
                        json.dumps(chunk.identifiers, ensure_ascii=False),
                        json.dumps(chunk.metadata, ensure_ascii=False),
                        model,
                        len(vector),
                        packed,
                        datetime.now().isoformat(timespec="seconds"),
                    ),
                )
            stale = [chunk_id for chunk_id in existing if chunk_id not in keep]
            if stale:
                placeholders = ",".join("?" for _ in stale)
                self.conn.execute(f"DELETE FROM vectors WHERE chunk_id IN ({placeholders})", stale)
            self._set_meta("last_success", datetime.now().isoformat(timespec="seconds"))
            self._set_meta("model", model)
        return {
            "total": len(chunks),
            "embedded": len(pending),
            "reused": len(chunks) - len(pending),
            "deleted": len(stale),
        }

    def search(
        self,
        query_vector: list[float],
        limit: int = 20,
        *,
        active_chunks: dict[str, KnowledgeChunk] | None = None,
    ) -> list[tuple[float, dict]]:
        """按余弦相似度返回前 limit 条结果，可用当前片段清单排除旧内容。"""
        query_norm = math.sqrt(sum(value * value for value in query_vector)) or 1.0
        scored = []
        # 不同模型即使向量维度相同也不能直接比较，查询时先按模型筛选，再检查维度。
        for row in self.conn.execute(
            "SELECT * FROM vectors WHERE model=? AND dimensions=? AND length(vector)=?",
            (self.embedding_client.model, len(query_vector), len(query_vector) * _FLOAT_BYTES),
        ):
            # 向量同步失败会保留旧库。取前 N 条之前先排除已删除、已换版的片段。
            active = active_chunks.get(row["chunk_id"]) if active_chunks is not None else None
            if active_chunks is not None and (
                not active or active.content_hash != row["content_hash"]
            ):
                continue
            values = array.array("f")
            values.frombytes(row["vector"])
            if len(values) != len(query_vector):
                continue
            norm = math.sqrt(sum(value * value for value in values)) or 1.0
            score = sum(a * b for a, b in zip(query_vector, values)) / (query_norm * norm)
            scored.append(
                (
                    score,
                    {
                        "chunk_id": row["chunk_id"],
                        "content": active.content if active else row["content"],
                        "source": active.source if active else row["source"],
                        "section": active.section if active else row["section"],
                        "identifiers": list(active.identifiers)
                        if active
                        else json.loads(row["identifiers_json"]),
                        "metadata": active.metadata if active else json.loads(row["metadata_json"]),
                    },
                )
            )
        scored.sort(key=lambda item: item[0], reverse=True)
        return scored[:limit]

    def close(self):
        """关闭索引连接并清除引用，允许重复调用。"""
        if self.conn:
            self.conn.close()
            self.conn = None

    def __enter__(self):
        """在上下文内复用当前打开的索引实例。"""
        return self

    def __exit__(self, *args):
        """离开上下文时关闭连接，异常继续交给调用方处理。"""
        self.close()

    def count(self) -> int:
        """统计当前模型名下的全部向量行，核对内容有效性需另用 matching_count。"""
        return self.conn.execute(
            "SELECT COUNT(*) FROM vectors WHERE model=?", (self.embedding_client.model,)
        ).fetchone()[0]

    def matching_count(self, chunks: list[KnowledgeChunk]) -> int:
        """只统计内容仍然有效、模型和维度一致的向量，不读取知识正文。"""
        active = {c.chunk_id: c.content_hash for c in chunks}
        dimensions = self.embedding_client.dimensions
        rows = self.conn.execute(
            """SELECT chunk_id, content_hash FROM vectors
               WHERE model=? AND dimensions=? AND length(vector)=?""",
            (self.embedding_client.model, dimensions, dimensions * _FLOAT_BYTES),
        )
        return sum(active.get(row["chunk_id"]) == row["content_hash"] for row in rows)

    def status(self) -> dict:
        """汇总当前模型的记录数、索引路径及库中最近一次同步成功时间。"""
        return {
            "vectors": self.count(),
            "last_success": self._get_meta("last_success"),
            "model": self.embedding_client.model,
            "path": str(self.path),
        }

    def _set_meta(self, key: str, value: str):
        """在当前事务中新增或替换一项索引元数据。"""
        self.conn.execute("INSERT OR REPLACE INTO index_meta(key,value) VALUES (?,?)", (key, value))

    def _get_meta(self, key: str) -> str:
        """读取同步记录等索引元数据，对未写入的键返回空字符串。"""
        row = self.conn.execute("SELECT value FROM index_meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else ""

    @staticmethod
    def _embedding_text(chunk: KnowledgeChunk) -> str:
        """将来源、章节和正文共同编码，使同一术语保留所在资料的上下文。"""
        return f"来源：{chunk.source}\n章节：{chunk.section}\n{chunk.content}"
