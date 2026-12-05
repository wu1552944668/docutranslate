# SPDX-FileCopyrightText: 2025 QinHan
# SPDX-License-Identifier: MPL-2.0

"""
本地 SQLite (WAL) 分片级内容寻址断点续传缓存：
- 基于 (agent_class, model_id, effective_system_prompt, glossary_dict, force_json) 生成 scope_hash，
  再与单分片 prompt_hash 组合成 cache_key，实现精确隔离与跨修订版分片级复用。
- 仅写入完整成功的译文分片；任何超时、熔断、重试耗尽、best_partial_result 或续写残缺结果绝不落盘。
- 使用 Python 内置 sqlite3 + WAL 模式，零外部依赖、天然防断电损坏、支持高并发读写。
- 内置 TTL + 最大容量 LRU 自动淘汰；支持通过环境变量切换是否成功后立即清理。
"""

import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
from typing import Any

CHECKPOINT_DB_FILENAME = "checkpoints.db"
_DB_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[str] = set()
_SQLITE_IN_BATCH_SIZE = 400


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    return default


def is_checkpoint_enabled() -> bool:
    return _env_bool("DOCUTRANSLATE_CHECKPOINT_ENABLE", True)


def is_cleanup_on_success_enabled() -> bool:
    # 默认保留短期分片缓存（受 TTL 与容量 LRU 约束），可复用自动术语表并支持微调文档续翻；
    # 如需严格“阅后即焚”，可设置 DOCUTRANSLATE_CHECKPOINT_CLEANUP_ON_SUCCESS=true
    return _env_bool("DOCUTRANSLATE_CHECKPOINT_CLEANUP_ON_SUCCESS", False)


def get_checkpoint_dir() -> str:
    env_dir = os.environ.get("DOCUTRANSLATE_OUTPUT_DIR", "").strip()
    if env_dir:
        out_dir = env_dir
    elif os.path.isdir("/app/output") or os.path.isdir("/app"):
        out_dir = "/app/output"
    else:
        out_dir = os.path.join(tempfile.gettempdir(), "docutranslate_checkpoints")
    os.makedirs(out_dir, exist_ok=True)
    return out_dir


def get_checkpoint_db_path(out_dir: str | None = None) -> str:
    base_dir = out_dir or get_checkpoint_dir()
    return os.path.join(base_dir, CHECKPOINT_DB_FILENAME)


def compute_prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8", errors="replace")).hexdigest()[:24]


def _canonical_glossary_json(glossary_dict: dict[str, Any] | None) -> str:
    if not glossary_dict:
        return ""
    try:
        return json.dumps(glossary_dict, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except TypeError:
        normalized = {str(k): str(v) for k, v in glossary_dict.items()}
        return json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_scope_hash(
    agent_class: str,
    model_id: str,
    system_prompt: str | None,
    glossary_dict: dict[str, Any] | None,
    force_json: bool,
) -> str:
    hasher = hashlib.sha256()
    parts = (
        f"agent={agent_class or ''}",
        f"model={model_id or ''}",
        f"json={1 if force_json else 0}",
        f"sys={system_prompt or ''}",
        f"glossary={_canonical_glossary_json(glossary_dict)}",
    )
    for part in parts:
        encoded = part.encode("utf-8", errors="replace")
        hasher.update(f"{len(encoded)}:".encode("ascii"))
        hasher.update(encoded)
        hasher.update(b"\n")
    return hasher.hexdigest()[:24]


def compute_task_hash(scope_hash: str, prompts: list[str]) -> str:
    hasher = hashlib.sha256()
    hasher.update(scope_hash.encode("ascii"))
    hasher.update(f"|{len(prompts)}|".encode("ascii"))
    for prompt in prompts:
        encoded = prompt.encode("utf-8", errors="replace")
        hasher.update(f"{len(encoded)}:".encode("ascii"))
        hasher.update(encoded)
        hasher.update(b"\n")
    return hasher.hexdigest()[:16]


def make_cache_key(scope_hash: str, prompt_hash: str) -> str:
    return f"{scope_hash}:{prompt_hash}"


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def ensure_db_initialized(db_path: str) -> None:
    if db_path in _INITIALIZED_DBS and os.path.exists(db_path):
        return
    with _DB_INIT_LOCK:
        if db_path in _INITIALIZED_DBS and os.path.exists(db_path):
            return
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        with _connect(db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chunk_cache (
                    cache_key TEXT PRIMARY KEY,
                    scope_hash TEXT NOT NULL,
                    task_hash TEXT NOT NULL,
                    prompt_hash TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    last_used_at REAL NOT NULL,
                    size_bytes INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chunk_cache_task ON chunk_cache(task_hash)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_chunk_cache_last_used ON chunk_cache(last_used_at)"
            )
        _INITIALIZED_DBS.add(db_path)


def load_cached_chunks(
    db_path: str,
    index_to_cache_key: dict[int, str],
    logger: logging.Logger,
) -> dict[int, Any]:
    if not index_to_cache_key:
        return {}
    cached_by_key: dict[str, Any] = {}
    unique_keys = list(set(index_to_cache_key.values()))
    now = time.time()

    try:
        ensure_db_initialized(db_path)
        with _connect(db_path) as conn:
            hit_keys: list[str] = []
            for start in range(0, len(unique_keys), _SQLITE_IN_BATCH_SIZE):
                batch = unique_keys[start : start + _SQLITE_IN_BATCH_SIZE]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"SELECT cache_key, result_json FROM chunk_cache WHERE cache_key IN ({placeholders})",
                    batch,
                ).fetchall()
                for cache_key, result_json in rows:
                    try:
                        cached_by_key[cache_key] = json.loads(result_json)
                        hit_keys.append(cache_key)
                    except json.JSONDecodeError:
                        continue

            if hit_keys:
                for start in range(0, len(hit_keys), _SQLITE_IN_BATCH_SIZE):
                    batch = hit_keys[start : start + _SQLITE_IN_BATCH_SIZE]
                    placeholders = ",".join("?" for _ in batch)
                    conn.execute(
                        f"UPDATE chunk_cache SET last_used_at = ? WHERE cache_key IN ({placeholders})",
                        [now, *batch],
                    )
    except sqlite3.Error as e:
        logger.warning(f"读取 SQLite 断点缓存失败（将跳过缓存继续翻译）: {e}")
        return {}

    return {
        idx: cached_by_key[cache_key]
        for idx, cache_key in index_to_cache_key.items()
        if cache_key in cached_by_key
    }


def save_cached_chunk(
    db_path: str,
    cache_key: str,
    scope_hash: str,
    task_hash: str,
    prompt_hash: str,
    result: Any,
    logger: logging.Logger,
) -> None:
    try:
        result_json = json.dumps(result, ensure_ascii=False)
    except TypeError as e:
        logger.warning(f"分片结果无法序列化为 JSON，跳过写入断点缓存: {e}")
        return

    now = time.time()
    size_bytes = len(result_json.encode("utf-8", errors="replace"))
    try:
        ensure_db_initialized(db_path)
        with _connect(db_path) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO chunk_cache (
                    cache_key, scope_hash, task_hash, prompt_hash,
                    result_json, created_at, last_used_at, size_bytes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (cache_key, scope_hash, task_hash, prompt_hash, result_json, now, now, size_bytes),
            )
    except sqlite3.Error as e:
        logger.warning(f"写入 SQLite 断点缓存失败: {e}")


def delete_task_checkpoints(
    db_path: str,
    task_hash: str,
    logger: logging.Logger,
) -> None:
    try:
        ensure_db_initialized(db_path)
        with _connect(db_path) as conn:
            cur = conn.execute("DELETE FROM chunk_cache WHERE task_hash = ?", (task_hash,))
            if cur.rowcount:
                logger.info(f"任务已 100% 成功完成，已按配置清理 {cur.rowcount} 条专属断点缓存。")
    except sqlite3.Error as e:
        logger.warning(f"清理 SQLite 断点缓存失败: {e}")


def prune_old_checkpoints(db_path: str, logger: logging.Logger) -> None:
    try:
        max_mb = float(os.environ.get("DOCUTRANSLATE_CHECKPOINT_MAX_MB", "1024"))
        max_age_days = float(os.environ.get("DOCUTRANSLATE_CHECKPOINT_MAX_AGE_DAYS", "7"))
    except ValueError:
        max_mb = 1024.0
        max_age_days = 7.0

    max_bytes = int(max(1.0, max_mb) * 1024 * 1024)
    cutoff_ts = time.time() - max(0.0, max_age_days) * 86400.0

    try:
        ensure_db_initialized(db_path)
        with _connect(db_path) as conn:
            # 1. 先按 TTL 清理超过保留天数的记录
            cur_ttl = conn.execute(
                "DELETE FROM chunk_cache WHERE last_used_at < ?",
                (cutoff_ts,),
            )
            removed_ttl = cur_ttl.rowcount

            # 2. 若总大小仍超过容量上限，按 LRU（最久未使用）淘汰
            total_bytes = conn.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) FROM chunk_cache"
            ).fetchone()[0]
            removed_lru = 0
            if total_bytes > max_bytes:
                rows = conn.execute(
                    "SELECT cache_key, size_bytes FROM chunk_cache ORDER BY last_used_at ASC"
                ).fetchall()
                to_delete: list[str] = []
                for cache_key, size_bytes in rows:
                    if total_bytes <= max_bytes:
                        break
                    to_delete.append(cache_key)
                    total_bytes -= size_bytes
                for start in range(0, len(to_delete), _SQLITE_IN_BATCH_SIZE):
                    batch = to_delete[start : start + _SQLITE_IN_BATCH_SIZE]
                    placeholders = ",".join("?" for _ in batch)
                    conn.execute(
                        f"DELETE FROM chunk_cache WHERE cache_key IN ({placeholders})",
                        batch,
                    )
                removed_lru = len(to_delete)

        if removed_ttl or removed_lru:
            logger.info(
                f"SQLite 断点缓存自动清理完成: 过期清理={removed_ttl} 条, 容量LRU清理={removed_lru} 条"
            )
    except sqlite3.Error as e:
        logger.warning(f"自动清理 SQLite 断点缓存失败: {e}")
