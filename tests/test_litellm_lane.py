import asyncio
import importlib.util
import json
import os
import sys

import pytest


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "litellm"))

_spec = importlib.util.spec_from_file_location(
    "shunt_litellm", os.path.join(REPO, "litellm", "shunt_litellm.py")
)
module = importlib.util.module_from_spec(_spec)
sys.modules["shunt_litellm"] = module
_spec.loader.exec_module(module)
from plugin import modes


@pytest.fixture
def handler():
    pytest.importorskip("litellm")
    return module.ShuntHandler()


def pre(handler, data, call_type="completion"):
    return asyncio.run(handler.async_pre_call_hook(None, None, data, call_type))


def data(model, content="question", **extra):
    return {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        **extra,
    }


def test_bulk_reader_alias(handler):
    result = pre(handler, data("shunt/bulk-reader"))

    # Routing is config-SSOT: the alias itself is a model_list entry; the
    # callback must NOT rewrite data["model"] to an env-var worker.
    assert result["model"] == "shunt/bulk-reader"
    assert result["messages"][0]["content"] == modes.BULK_READER_INSTRUCTIONS
    assert result["messages"][0]["role"] == "system"
    assert result["metadata"]["shunt_mode"] == "bulk-reader"
    assert result["metadata"]["shunt_corpus_tokens"] == len("question") // 4


def test_code_writer_alias(handler):
    result = pre(handler, data("shunt/code-writer"))

    assert result["model"] == "shunt/code-writer"
    assert result["messages"][0]["content"] == modes.CODE_WRITER_INSTRUCTIONS
    assert result["metadata"]["shunt_mode"] == "code-writer"


def test_default_temperature(handler):
    result = pre(handler, data("shunt/bulk-reader"))

    assert result["temperature"] == 0.2


def test_caller_temperature(handler):
    result = pre(handler, data("shunt/bulk-reader", temperature=0.73))

    assert result["temperature"] == 0.73


def test_call_type_agnostic(handler):
    # The proxy reports "acompletion" for /v1/chat/completions in some
    # LiteLLM versions; the lane must fire regardless of call_type.
    for call_type in ("completion", "acompletion", "anthropic_messages"):
        result = pre(handler, data("shunt/bulk-reader"), call_type)
        assert result["messages"][0]["content"] == modes.BULK_READER_INSTRUCTIONS


def test_corpus_guard(handler, monkeypatch):
    monkeypatch.setenv("SHUNT_MAX_CORPUS_TOKENS", "1")

    with pytest.raises(Exception) as error:
        pre(handler, data("shunt/bulk-reader", "x" * 100))

    assert error.value.status_code == 400


def test_kill_switch(handler, monkeypatch):
    monkeypatch.setenv("SHUNT_DISABLE_HOOK", "1")
    payload = data("shunt/bulk-reader")

    result = pre(handler, payload)

    assert result is payload
    assert "temperature" not in payload


def test_non_shunt_is_unchanged(handler):
    payload = data("regular-model")

    result = pre(handler, payload)

    assert result is payload
    assert result == payload


def test_shunt_model_without_messages_is_unchanged(handler):
    # e.g. an embeddings-shaped payload carrying a shunt model string
    payload = {"model": "shunt/bulk-reader", "input": "abc"}

    result = pre(handler, payload)

    assert result is payload


def test_post_success_footer(handler):
    payload = pre(handler, data("shunt/bulk-reader", "x" * 40))
    response = {
        "model": "mock-worker",
        "choices": [{"message": {"role": "assistant", "content": "answer"}}],
    }

    asyncio.run(handler.async_post_call_success_hook(payload, None, response))

    assert response["choices"][0]["message"]["content"] == (
        "answer [shunt: ~10 corpus tokens | delegated to bulk-reader@mock-worker]"
    )


def test_empty_post_response(handler):
    payload = pre(handler, data("shunt/bulk-reader"))
    response = {
        "choices": [{"message": {"role": "assistant", "content": ""}}],
    }

    with pytest.raises(Exception) as error:
        asyncio.run(handler.async_post_call_success_hook(payload, None, response))

    assert error.value.status_code == 502


def test_stats(handler, tmp_path, monkeypatch):
    stats_file = tmp_path / "stats.jsonl"
    monkeypatch.setenv("SHUNT_LITELLM_STATS_FILE", str(stats_file))
    payload = pre(handler, data("shunt/bulk-reader", "x" * 40))

    asyncio.run(
        handler.async_log_success_event(
            {
                "litellm_params": {
                    "metadata": payload["metadata"],
                },
                "model": "mock-worker",
            },
            {
                "model": "mock-worker",
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 8,
                },
            },
            None,
            None,
        )
    )

    record = json.loads(stats_file.read_text(encoding="utf-8"))
    assert set(record) == {
        "ts",
        "mode",
        "model",
        "prompt_tokens",
        "completion_tokens",
        "corpus_tokens",
    }
    assert record["mode"] == "bulk-reader"
    assert record["model"] == "mock-worker"
    assert record["prompt_tokens"] == 12
    assert record["completion_tokens"] == 8
    assert record["corpus_tokens"] == 10


def test_non_shunt_stats_silent(handler, tmp_path, monkeypatch):
    stats_file = tmp_path / "stats.jsonl"
    monkeypatch.setenv("SHUNT_LITELLM_STATS_FILE", str(stats_file))

    asyncio.run(
        handler.async_log_success_event(
            {"litellm_params": {"metadata": {}}}, {"usage": {}}, None, None
        )
    )

    assert not stats_file.exists()
