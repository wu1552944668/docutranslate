import asyncio
import logging
import os
import sqlite3
import time

from docutranslate.agents.agent import Agent, AgentConfig
from docutranslate.agents.checkpoint import (
    compute_prompt_hash,
    compute_scope_hash,
    get_checkpoint_db_path,
    load_cached_chunks,
    make_cache_key,
    prune_old_checkpoints,
    save_cached_chunk,
)


def _make_agent(
    model_id: str = "test-model",
    system_prompt: str = "Translate to zh",
    glossary_dict: dict[str, str] | None = None,
) -> Agent:
    config = AgentConfig(
        base_url="https://example.invalid/v1",
        api_key="test-key",
        model_id=model_id,
        concurrent=2,
        retry=0,
        logger=logging.getLogger("test_checkpoint"),
    )
    agent = Agent(config)
    agent.system_prompt = system_prompt
    if glossary_dict is not None:
        agent.glossary_dict = glossary_dict
    return agent


def test_scope_hash_isolates_agent_model_prompt_glossary_and_json():
    h_base = compute_scope_hash("SegmentsTranslateAgent", "gpt-4o", "Translate to zh", {"AI": "人工智能"}, False)
    h_agent = compute_scope_hash("GlossaryAgent", "gpt-4o", "Translate to zh", {"AI": "人工智能"}, False)
    h_model = compute_scope_hash("SegmentsTranslateAgent", "deepseek-chat", "Translate to zh", {"AI": "人工智能"}, False)
    h_lang = compute_scope_hash("SegmentsTranslateAgent", "gpt-4o", "Translate to ja", {"AI": "人工智能"}, False)
    h_gloss = compute_scope_hash("SegmentsTranslateAgent", "gpt-4o", "Translate to zh", {"AI": "智械"}, False)
    h_json = compute_scope_hash("SegmentsTranslateAgent", "gpt-4o", "Translate to zh", {"AI": "人工智能"}, True)

    assert len({h_base, h_agent, h_model, h_lang, h_gloss, h_json}) == 6

    # Key order in glossary_dict should NOT change scope_hash
    h_gloss_order = compute_scope_hash(
        "SegmentsTranslateAgent",
        "gpt-4o",
        "Translate to zh",
        {"B": "乙", "A": "甲"},
        False,
    )
    h_gloss_order_2 = compute_scope_hash(
        "SegmentsTranslateAgent",
        "gpt-4o",
        "Translate to zh",
        {"A": "甲", "B": "乙"},
        False,
    )
    assert h_gloss_order == h_gloss_order_2


def test_sqlite_resume_and_cross_revision_chunk_reuse(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCUTRANSLATE_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("DOCUTRANSLATE_CHECKPOINT_ENABLE", "true")
    monkeypatch.setenv("DOCUTRANSLATE_CHECKPOINT_CLEANUP_ON_SUCCESS", "false")

    prompts_v1 = ["chunk-1", "chunk-2", "chunk-1"]

    # Run 1: chunk-2 fails, chunks 1 & 3 succeed
    agent1 = _make_agent(system_prompt="Translate to Chinese", glossary_dict={"foo": "福"})
    sent_run1: list[str] = []

    async def fake_send_run1(client, prompt, system_prompt, **kwargs):
        sent_run1.append(prompt)
        if prompt == "chunk-2":
            with agent1.unresolved_error_lock:
                agent1.unresolved_error_count += 1
            return kwargs["error_result_handler"](prompt, agent1.logger)
        return f"ZH:{prompt}"

    monkeypatch.setattr(agent1, "send_async", fake_send_run1)
    # Note: system_prompt=None mimics SegmentsTranslateAgent/MDTranslateAgent using self.system_prompt
    res1 = asyncio.run(agent1.send_prompts_async(prompts_v1))
    assert res1 == ["ZH:chunk-1", "chunk-2", "ZH:chunk-1"]
    assert len(sent_run1) == 3

    db_path = get_checkpoint_db_path(str(tmp_path))
    assert os.path.exists(db_path)

    # Run 2: retry same document -> only chunk-2 is sent; cached chunks trigger progress_callback
    progress_events: list[tuple[int, int]] = []
    agent2 = _make_agent(system_prompt="Translate to Chinese", glossary_dict={"foo": "福"})
    agent2.progress_callback = lambda cur, tot: progress_events.append((cur, tot))
    sent_run2: list[str] = []

    async def fake_send_run2(client, prompt, system_prompt, **kwargs):
        sent_run2.append(prompt)
        return f"ZH:{prompt}"

    monkeypatch.setattr(agent2, "send_async", fake_send_run2)
    res2 = asyncio.run(agent2.send_prompts_async(prompts_v1))
    assert res2 == ["ZH:chunk-1", "ZH:chunk-2", "ZH:chunk-1"]
    assert sent_run2 == ["chunk-2"]
    assert len(progress_events) == 3
    assert progress_events[-1] == (3, 3)

    # Run 3 (cross-revision reuse): edit chunk-2 -> chunk-2-edited, unchanged chunk-1 still hits cache!
    prompts_v2 = ["chunk-1", "chunk-2-edited", "chunk-1"]
    agent3 = _make_agent(system_prompt="Translate to Chinese", glossary_dict={"foo": "福"})
    sent_run3: list[str] = []

    async def fake_send_run3(client, prompt, system_prompt, **kwargs):
        sent_run3.append(prompt)
        return f"ZH:{prompt}"

    monkeypatch.setattr(agent3, "send_async", fake_send_run3)
    res3 = asyncio.run(agent3.send_prompts_async(prompts_v2))
    assert res3 == ["ZH:chunk-1", "ZH:chunk-2-edited", "ZH:chunk-1"]
    assert sent_run3 == ["chunk-2-edited"]

    # Run 4: changing self.system_prompt (e.g. target language) or glossary_dict must NOT hit old cache
    agent4 = _make_agent(system_prompt="Translate to Japanese", glossary_dict={"foo": "福"})
    sent_run4: list[str] = []

    async def fake_send_run4(client, prompt, system_prompt, **kwargs):
        sent_run4.append(prompt)
        return f"JA:{prompt}"

    monkeypatch.setattr(agent4, "send_async", fake_send_run4)
    res4 = asyncio.run(agent4.send_prompts_async(["chunk-1"]))
    assert res4 == ["JA:chunk-1"]
    assert sent_run4 == ["chunk-1"]


def test_partial_result_is_never_cached_and_optional_cleanup_on_success(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCUTRANSLATE_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("DOCUTRANSLATE_CHECKPOINT_ENABLE", "true")
    monkeypatch.setenv("DOCUTRANSLATE_CHECKPOINT_CLEANUP_ON_SUCCESS", "true")

    prompts = ["p1", "p2"]
    agent = _make_agent(system_prompt="sys")

    async def fake_send_partial(client, prompt, system_prompt, **kwargs):
        if prompt == "p2":
            agent._mark_trace_failed()
            with agent.unresolved_error_lock:
                agent.unresolved_error_count += 1
            return {"0": "partial-only"}
        return {"0": "full-ok"}

    monkeypatch.setattr(agent, "send_async", fake_send_partial)
    res = asyncio.run(agent.send_prompts_async(prompts))
    assert res == [{"0": "full-ok"}, {"0": "partial-only"}]

    db_path = get_checkpoint_db_path(str(tmp_path))
    scope_hash = compute_scope_hash("Agent", "test-model", "sys", None, False)
    key_map = {
        1: make_cache_key(scope_hash, compute_prompt_hash("p1")),
        2: make_cache_key(scope_hash, compute_prompt_hash("p2")),
    }
    loaded = load_cached_chunks(db_path, key_map, agent.logger)
    assert loaded == {1: {"0": "full-ok"}}
    assert 2 not in loaded

    # Now succeed completely with CLEANUP_ON_SUCCESS=true -> task rows deleted
    agent_ok = _make_agent(system_prompt="sys")

    async def fake_send_ok(client, prompt, system_prompt, **kwargs):
        return {"0": "full-ok"}

    monkeypatch.setattr(agent_ok, "send_async", fake_send_ok)
    res_ok = asyncio.run(agent_ok.send_prompts_async(prompts))
    assert res_ok == [{"0": "full-ok"}, {"0": "full-ok"}]
    assert load_cached_chunks(db_path, key_map, agent_ok.logger) == {}


def test_ttl_pruning_removes_expired_chunks(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCUTRANSLATE_CHECKPOINT_MAX_AGE_DAYS", "1")
    db_path = get_checkpoint_db_path(str(tmp_path))
    logger = logging.getLogger("test_checkpoint_prune")

    save_cached_chunk(db_path, "s:old", "s", "t1", "old", "old-res", logger)
    save_cached_chunk(db_path, "s:new", "s", "t2", "new", "new-res", logger)

    # Backdate old entry by 3 days
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE chunk_cache SET last_used_at = ? WHERE cache_key = ?",
            (time.time() - 3 * 86400, "s:old"),
        )

    prune_old_checkpoints(db_path, logger)
    loaded = load_cached_chunks(db_path, {1: "s:old", 2: "s:new"}, logger)
    assert 1 not in loaded
    assert loaded[2] == "new-res"
