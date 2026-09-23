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


def test_bulk_reader_alias(handler, monkeypatch):
    monkeypatch.setenv("SHUNT_BULK_MODEL", "bulk-backend")
    result = pre(handler, data("shunt/bulk-reader"))

    assert result["model"] == "bulk-backend"
    assert result["messages"][0]["content"] == modes.BULK_READER_INSTRUCTIONS


def test_code_writer_alias(handler, monkeypatch):
    monkeypatch.setenv("SHUNT_WRITE_MODEL", "write-backend")
    result = pre(handler, data("shunt/code-writer"))

    assert result["model"] == "write-backend"
    assert result["messages"][0]["content"] == modes.CODE_WRITER_INSTRUCTIONS


def test_default_temperature(handler):
    result = pre(handler, data("shunt/bulk-reader"))

    assert result["temperature"] == 0.2


def test_caller_temperature(handler):
    result = pre(handler, data("shunt/bulk-reader", temperature=0.73))

    assert result["temperature"] == 0.73


def test_corpus_guard(handler, monkeypatch):
    monkeypatch.setenv("SHUNT_MAX_CORPUS_TOKENS", "1")

    with pytest.raises(Exception) as error:
        pre(handler, data("shunt/bulk-reader", "x" * 100))

    assert error.value.status_code == 400


def test_non_shunt_is_unchanged(handler):
    payload = data("regular-model")
    result = pre(handler, payload)

    assert result is payload
    assert result == payload


def test_post_success_footer(handler, monkeypatch):
    monkeypatch.setenv("SHUNT_BULK_MODEL", "bulk-backend")
    payload = pre(handler, data("shunt/bulk-reader", "x" * 40))
    response = {
        "choices": [{"message": {"role": "assistant", "content": "answer"}}],
    }

    asyncio.run(handler.async_post_call_success_hook(payload, None, response))

    assert response["choices"][0]["message"]["content"] == (
        "answer [shunt: ~10 corpus tokens | delegated to bulk-reader@bulk-backend]"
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
    monkeypatch.setenv("SHUNT_BULK_MODEL", "bulk-backend")
    monkeypatch.setenv("SHUNT_LITELLM_STATS_FILE", str(stats_file))
    payload = pre(handler, data("shunt/bulk-reader", "x" * 40))

    asyncio.run(
        handler.async_log_success_event(
            {
                "litellm_params": {
                    "metadata": payload["metadata"],
                },
                "model": "bulk-backend",
            },
            {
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
    assert record["model"] == "bulk-backend"
    assert record["prompt_tokens"] == 12
    assert record["completion_tokens"] == 8
    assert record["corpus_tokens"] == 10


def test_non_completion_is_unchanged(handler):
    payload = data("shunt/bulk-reader")
    result = pre(handler, payload, "embedding")

    assert result is payload
    assert result == payload