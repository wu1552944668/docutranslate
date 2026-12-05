import asyncio
import json
import logging
import os

from docutranslate.agents.agent import Agent, AgentConfig
from docutranslate.agents.checkpoint import (
    compute_prompt_hash,
    compute_task_hash,
    get_checkpoint_path,
    load_checkpoint,
)


def _make_agent(model_id: str = "test-model") -> Agent:
    config = AgentConfig(
        base_url="https://example.invalid/v1",
        api_key="test-key",
        model_id=model_id,
        concurrent=2,
        retry=0,
        logger=logging.getLogger("test_checkpoint"),
    )
    return Agent(config)


def test_task_hash_isolates_model_and_system_prompt():
    prompts = ["Hello world", "Second paragraph"]
    h_base = compute_task_hash("gpt-4o", "Translate to zh", False, prompts)
    h_model = compute_task_hash("deepseek-chat", "Translate to zh", False, prompts)
    h_lang = compute_task_hash("gpt-4o", "Translate to ja", False, prompts)
    h_json = compute_task_hash("gpt-4o", "Translate to zh", True, prompts)
    h_prompts = compute_task_hash("gpt-4o", "Translate to zh", False, ["Hello worldSecond", " paragraph"])

    assert len({h_base, h_model, h_lang, h_json, h_prompts}) == 5


def test_checkpoint_resume_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCUTRANSLATE_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("DOCUTRANSLATE_CHECKPOINT_ENABLE", "true")

    prompts = ["chunk-1", "chunk-2", "chunk-1"]
    system_prompt = "Translate to Chinese"

    # Run 1: chunk 2 fails (triggers error_result_handler), chunks 1 & 3 succeed
    agent1 = _make_agent()
    sent_run1: list[str] = []

    async def fake_send_run1(client, prompt, system_prompt, **kwargs):
        sent_run1.append(prompt)
        if prompt == "chunk-2":
            with agent1.unresolved_error_lock:
                agent1.unresolved_error_count += 1
            return kwargs["error_result_handler"](prompt, agent1.logger)
        return f"ZH:{prompt}"

    monkeypatch.setattr(agent1, "send_async", fake_send_run1)
    res1 = asyncio.run(agent1.send_prompts_async(prompts, system_prompt=system_prompt))
    assert res1 == ["ZH:chunk-1", "chunk-2", "ZH:chunk-1"]
    assert len(sent_run1) == 3

    task_hash = compute_task_hash("test-model", system_prompt, False, prompts)
    cp_file = get_checkpoint_path(str(tmp_path), task_hash)
    assert os.path.exists(cp_file)

    # Inject a corrupted line to verify resilience
    with open(cp_file, "a", encoding="utf-8") as f:
        f.write("{corrupted-json-line\n")

    # Run 2: only chunk-2 should be sent; cached chunks must also trigger progress_callback
    progress_events: list[tuple[int, int]] = []
    agent2 = _make_agent()
    agent2.progress_callback = lambda cur, tot: progress_events.append((cur, tot))
    sent_run2: list[str] = []

    async def fake_send_run2(client, prompt, system_prompt, **kwargs):
        sent_run2.append(prompt)
        return f"ZH:{prompt}"

    monkeypatch.setattr(agent2, "send_async", fake_send_run2)
    res2 = asyncio.run(agent2.send_prompts_async(prompts, system_prompt=system_prompt))
    assert res2 == ["ZH:chunk-1", "ZH:chunk-2", "ZH:chunk-1"]
    assert sent_run2 == ["chunk-2"]
    assert len(progress_events) == 3
    assert progress_events[-1] == (3, 3)
    # Auto-cleaned after 100% success
    assert not os.path.exists(cp_file)


def test_partial_result_is_not_cached_as_success(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCUTRANSLATE_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("DOCUTRANSLATE_CHECKPOINT_ENABLE", "true")

    prompts = ["p1", "p2"]
    agent = _make_agent()

    async def fake_send_partial(client, prompt, system_prompt, **kwargs):
        if prompt == "p2":
            # Simulate best_partial_result return path where error_result_handler is NOT called
            agent._mark_trace_failed()
            with agent.unresolved_error_lock:
                agent.unresolved_error_count += 1
            return {"0": "partial-only"}
        return {"0": "full-ok"}

    monkeypatch.setattr(agent, "send_async", fake_send_partial)
    res = asyncio.run(agent.send_prompts_async(prompts, system_prompt="sys"))
    assert res == [{"0": "full-ok"}, {"0": "partial-only"}]

    task_hash = compute_task_hash("test-model", "sys", False, prompts)
    cp_file = get_checkpoint_path(str(tmp_path), task_hash)
    assert os.path.exists(cp_file)

    expected = {1: compute_prompt_hash("p1"), 2: compute_prompt_hash("p2")}
    loaded = load_checkpoint(cp_file, expected, agent.logger)
    assert loaded == {1: {"0": "full-ok"}}
    assert 2 not in loaded
