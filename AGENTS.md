# AGENTS.md — DocuTranslate Fork Maintenance Guide

本仓库是 [`xunbu/docutranslate`](https://github.com/xunbu/docutranslate) 的自托管持久化增强 Fork（`wu1552944668/docutranslate`）。

## 1. Fork 定位与设计原则

- **与上游的核心差异**：上游坚持“无本地持久化存储”，因此无法跨重启/跨会话断点续传；本 Fork 面向 NAS / Docker 自托管场景，提供**本地 SQLite (WAL) 分片级内容寻址断点续传**。
- **最小侵入边界**：为了便于持续同步上游新版本，所有 Fork 专属能力应严格收敛在以下文件中，避免改动业务工作流（`workflow/`、`translator/`、`converter/`、`app.py`）：
  - `docutranslate/agents/checkpoint.py`：独立的 SQLite WAL 分片缓存与清理实现（零外部依赖，仅使用标准库 `sqlite3`）。
  - `docutranslate/agents/agent.py`：仅在 `send_prompts_async` 与失败/残缺路径挂载最小钩子（同步 `send_prompts` 已统一委托给 `send_prompts_async`，无需重复实现）。
  - `Dockerfile`：保持上游多阶段构建、`pandoc`、`HEALTHCHECK` 和 PID 1 启动方式，仅追加 `/app/output` 挂载与断点环境变量默认值。
  - `tests/test_checkpoint.py`：断点续传专项单元测试。
  - `本地断点续传修改版使用说明.txt`：面向用户的部署与功能说明。

## 2. 断点续传核心不变量（修改代码时必须遵守）

1. **多维指纹隔离**：
   - 子类（`SegmentsTranslateAgent`、`MDTranslateAgent`、`GlossaryAgent`）把目标语言与自定义提示词保存在 `self.system_prompt`，调用 `send_prompts_async` 时传 `system_prompt=None`；术语表则保存在 `self.glossary_dict`。
   - 因此 `scope_hash` **必须**综合 `type(self).__name__`、`model_id`、`effective_system_prompt`（`self.system_prompt if system_prompt is None else system_prompt`）、规范化排序后的 `glossary_dict` 以及 `force_json`。
2. **分片级内容寻址**：
   - 主键为 `cache_key = f"{scope_hash}:{prompt_hash}"`，保证修改原文档个别段落后重传，其余未改动分片仍可 100% 命中缓存。
   - 命中缓存时**必须**递增 `count` 并触发 `self.progress_callback(count, total)`，确保前端进度条同步推进。
3. **严格拒绝脏数据**：
   - 任何超时、触发错误熔断、重试耗尽（包括返回 `best_partial_result` 或续写不完整触发 `PartialAgentResultError` / `AgentResultError`）的分片，必须调用 `_mark_trace_failed()`，**严禁**写入 `chunk_cache`。
4. **可配置的生命周期**：
   - `DOCUTRANSLATE_CHECKPOINT_ENABLE`（默认 `true`）
   - `DOCUTRANSLATE_OUTPUT_DIR`（容器内默认 `/app/output`）
   - `DOCUTRANSLATE_CHECKPOINT_MAX_MB`（默认 `1024`，超限时按 `last_used_at` LRU 淘汰）
   - `DOCUTRANSLATE_CHECKPOINT_MAX_AGE_DAYS`（默认 `7`，超期自动 TTL 清理）
   - `DOCUTRANSLATE_CHECKPOINT_CLEANUP_ON_SUCCESS`（默认 `false`，保留短期缓存以支持自动术语表稳定复用及微调文档续翻；设为 `true` 可切换为 100% 成功后立即清理该批次记录）

## 3. 同步上游与回归测试

```bash
# 1. 拉取并合并上游主干
git fetch upstream
git merge upstream/main

# 2. 运行断点续传专项测试与全部 Agent 回归测试
uv run pytest --no-cov tests/test_checkpoint.py tests/test_agents -q
```

## 4. NAS (ARM64) 构建与部署约定

- NAS 宿主机 `127.0.0.1:8010` 已被极空间系统 `transcode` 占用，容器需通过端口映射对外暴露（当前线上映射为 **`32223:8010`**）。
- 断点数据库位于容器 `/app/output/checkpoints.db`，必须挂载宿主机持久化目录（如 `/tmp/zfsv3/nvme12/17633873904/data/docker_sources/docutranslate/output:/app/output`）。
- 若 ARM64 环境清华 PyPI 源缺少特定版本 `uv` wheel，构建时可通过 `--build-arg UV_INDEX_URL=https://pypi.org/simple`（必要时配合本地代理）回退至官方源。
