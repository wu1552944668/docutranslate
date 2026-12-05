# SPDX-FileCopyrightText: 2025 QinHan
# SPDX-License-Identifier: MPL-2.0

"""
本地断点续传（Hash 隔离）模块：
- 基于 model_id + system_prompt + force_json + 全部 prompts 生成任务指纹，避免换模型/换目标语言/换提示词时缓存串扰。
- 每条记录按 (index, prompt_hash) 精确匹配，O(1) 恢复，支持文档内重复段落。
- 仅将完整成功的结果标记为 success 写入 JSONL；失败、超时、截断残缺结果绝不缓存为成功。
- 任务 100% 成功后自动清理断点文件，并内置容量/过期自动清理，避免占用磁盘。
"""

import hashlib
import json
import logging
import os
import tempfile
import time
from typing import Any

CHECKPOINT_FILE_PREFIX = "checkpoint_hash_"
CHECKPOINT_FILE_SUFFIX = ".jsonl"


def is_checkpoint_enabled() -> bool:
    raw = os.environ.get("DOCUTRANSLATE_CHECKPOINT_ENABLE", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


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


def compute_prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8", errors="replace")).hexdigest()[:16]


def compute_task_hash(
    model_id: str,
    system_prompt: str | None,
    force_json: bool,
    prompts: list[str],
) -> str:
    hasher = hashlib.sha256()
    meta_parts = (
        f"model={model_id or ''}",
        f"json={1 if force_json else 0}",
        f"sys={system_prompt or ''}",
        f"count={len(prompts)}",
    )
    for part in meta_parts:
        encoded = part.encode("utf-8", errors="replace")
        hasher.update(f"{len(encoded)}:".encode("ascii"))
        hasher.update(encoded)
        hasher.update(b"\n")
    for prompt in prompts:
        encoded = prompt.encode("utf-8", errors="replace")
        hasher.update(f"{len(encoded)}:".encode("ascii"))
        hasher.update(encoded)
        hasher.update(b"\n")
    return hasher.hexdigest()[:16]


def get_checkpoint_path(out_dir: str, task_hash: str) -> str:
    return os.path.join(out_dir, f"{CHECKPOINT_FILE_PREFIX}{task_hash}{CHECKPOINT_FILE_SUFFIX}")


def load_checkpoint(
    checkpoint_file: str,
    expected_hashes: dict[int, str],
    logger: logging.Logger,
) -> dict[int, Any]:
    cached_results: dict[int, Any] = {}
    if not os.path.exists(checkpoint_file):
        return cached_results

    logger.info(f"检测到专属任务断点文件: {os.path.basename(checkpoint_file)}，尝试恢复...")
    bad_lines = 0
    try:
        with open(checkpoint_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    bad_lines += 1
                    continue
                if record.get("status") != "success":
                    continue
                idx = record.get("index")
                p_hash = record.get("prompt_hash")
                if isinstance(idx, int) and expected_hashes.get(idx) == p_hash:
                    cached_results[idx] = record.get("result")
    except OSError as e:
        logger.warning(f"读取断点文件失败: {e}")

    if bad_lines:
        logger.warning(f"断点文件中跳过 {bad_lines} 条损坏记录（可能因上次异常中断导致）")
    return cached_results


def append_checkpoint_record(
    checkpoint_file: str,
    prompt_index: int,
    prompt_hash: str,
    status: str,
    result: Any,
    logger: logging.Logger,
) -> None:
    record: dict[str, Any] = {
        "index": prompt_index,
        "prompt_hash": prompt_hash,
        "status": status,
    }
    if status == "success":
        record["result"] = result
    try:
        serialized = json.dumps(record, ensure_ascii=False)
    except TypeError as e:
        logger.warning(f"分片 {prompt_index} 结果无法序列化为 JSON，跳过写入断点: {e}")
        return

    try:
        with open(checkpoint_file, "a", encoding="utf-8") as f:
            f.write(serialized + "\n")
            f.flush()
    except OSError as e:
        logger.warning(f"写入断点文件失败: {e}")


def remove_checkpoint(checkpoint_file: str, logger: logging.Logger) -> None:
    if not os.path.exists(checkpoint_file):
        return
    try:
        os.remove(checkpoint_file)
        logger.info("任务已 100% 成功完成，已自动销毁专属断点文件。")
    except OSError as e:
        logger.warning(f"清理断点文件失败: {e}")


def prune_old_checkpoints(out_dir: str, logger: logging.Logger) -> None:
    try:
        max_mb = float(os.environ.get("DOCUTRANSLATE_CHECKPOINT_MAX_MB", "1024"))
        max_age_days = float(os.environ.get("DOCUTRANSLATE_CHECKPOINT_MAX_AGE_DAYS", "7"))
    except ValueError:
        max_mb = 1024.0
        max_age_days = 7.0

    max_bytes = int(max(1.0, max_mb) * 1024 * 1024)
    cutoff_ts = time.time() - max(0.0, max_age_days) * 86400.0

    entries: list[tuple[float, int, str]] = []
    total_bytes = 0
    try:
        for name in os.listdir(out_dir):
            if not (name.startswith(CHECKPOINT_FILE_PREFIX) and name.endswith(CHECKPOINT_FILE_SUFFIX)):
                continue
            path = os.path.join(out_dir, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if not os.path.isfile(path):
                continue
            entries.append((st.st_mtime, st.st_size, path))
            total_bytes += st.st_size
    except OSError:
        return

    if total_bytes <= max_bytes:
        return

    # 优先清理过期文件，若仍超限再按最旧优先清理
    entries.sort(key=lambda item: item[0])
    removed = 0
    for mtime, size, path in entries:
        if total_bytes <= max_bytes:
            break
        if mtime < cutoff_ts or total_bytes > max_bytes:
            try:
                os.remove(path)
                total_bytes -= size
                removed += 1
            except OSError:
                continue
    if removed:
        logger.info(f"断点目录超过容量阈值，已自动清理 {removed} 个旧断点文件。")
