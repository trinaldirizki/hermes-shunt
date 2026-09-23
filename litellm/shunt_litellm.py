"""LiteLLM gateway callback for hermes-shunt delegation aliases.

The callback moves only the delegation lane to the gateway. Read gating and
corpus assembly remain client-side in the Hermes plugin.
"""

from __future__ import annotations

import datetime as _datetime
import json
import os
from typing import Any

try:  # LiteLLM is optional so the source remains importable in Hermes.
    from litellm import CustomLogger
except Exception:  # pragma: no cover - exercised without the optional extra
    class CustomLogger:  # type: ignore[no-redef]
        pass

try:
    from litellm.proxy._types import HTTPException
except Exception:  # pragma: no cover - depends on optional gateway packages
    try:
        from fastapi import HTTPException  # type: ignore
    except Exception:
        class HTTPException(ValueError):  # type: ignore[no-redef]
            def __init__(self, status_code: int, detail: str):
                self.status_code = status_code
                self.detail = detail
                super().__init__(detail)


_BULK_INSTRUCTIONS = (
    "You are a precise code analyst. Read the provided files and answer the "
    "question concisely. Output structured bullets only. No greetings, no "
    "prose, no preambles, no summaries. Lead every bullet with the exact "
    "name, type, or line number. Use nested bullets for details. Skip "
    "anything the caller did not ask for."
)
_CODE_INSTRUCTIONS = (
    "You generate code files based on a spec and reference files. Match the "
    "existing patterns, conventions, naming, and style exactly. Output only "
    "the code — no explanations, no markdown fences unless asked. If the "
    "spec is ambiguous, make reasonable choices that match the patterns in "
    "the reference code."
)
_ALIAS_MODES = {
    "bulk-reader": _BULK_INSTRUCTIONS,
    "code-writer": _CODE_INSTRUCTIONS,
}


def _env_model(mode: str) -> str:
    name = "SHUNT_BULK_MODEL" if mode == "bulk-reader" else "SHUNT_WRITE_MODEL"
    return os.environ.get(name) or "deepseek-chat"


def _messages(data: dict[str, Any]) -> list[Any]:
    messages = data.get("messages")
    if isinstance(messages, list):
        return messages
    messages = []
    data["messages"] = messages
    return messages


def _content(message: Any) -> str:
    if isinstance(message, dict):
        value = message.get("content", "")
    else:
        value = getattr(message, "content", "")
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return str(value)


def _metadata(data: dict[str, Any]) -> dict[str, Any]:
    value = data.get("metadata")
    if not isinstance(value, dict):
        value = {}
        data["metadata"] = value
    return value


def _response_message(response: Any) -> Any:
    choices = response.get("choices") if isinstance(response, dict) else getattr(response, "choices", None)
    if not choices:
        return None
    choice = choices[0]
    return choice.get("message") if isinstance(choice, dict) else getattr(choice, "message", None)


def _set_message_content(message: Any, content: str) -> None:
    if isinstance(message, dict):
        message["content"] = content
    else:
        setattr(message, "content", content)


def _response_usage(response: Any) -> Any:
    return response.get("usage") if isinstance(response, dict) else getattr(response, "usage", None)


def _usage_value(usage: Any, *names: str) -> int:
    for name in names:
        value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0
    return 0


def _metadata_from_kwargs(kwargs: Any) -> dict[str, Any]:
    if not isinstance(kwargs, dict):
        return {}
    litellm_params = kwargs.get("litellm_params")
    if isinstance(litellm_params, dict) and isinstance(litellm_params.get("metadata"), dict):
        return litellm_params["metadata"]
    for key in ("metadata", "data"):
        value = kwargs.get(key)
        if isinstance(value, dict):
            if isinstance(value.get("metadata"), dict):
                return value["metadata"]
            if "shunt_mode" in value:
                return value
    return {}


class ShuntHandler(CustomLogger):
    """Rewrite shunt aliases and add gateway-side accounting."""

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        if call_type != "completion" or not isinstance(data, dict):
            return data
        model = data.get("model")
        if not isinstance(model, str) or not model.startswith("shunt/"):
            return data
        mode = model.removeprefix("shunt/")
        if mode not in _ALIAS_MODES:
            return data
        worker_model = _env_model(mode)
        messages = _messages(data)
        corpus = "".join(_content(message) for message in messages
                          if (message.get("role") if isinstance(message, dict)
                              else getattr(message, "role", None)) == "user")
        corpus_tokens = len(corpus) // 4
        try:
            max_tokens = int(os.environ.get("SHUNT_MAX_CORPUS_TOKENS", "100000"))
        except (TypeError, ValueError):
            max_tokens = 100000
        if corpus_tokens > max_tokens:
            raise HTTPException(
                status_code=400,
                detail=(f"corpus ≈{corpus_tokens} tokens exceeds the worker limit "
                        f"({max_tokens}). split the batch into smaller calls or "
                        "raise SHUNT_MAX_CORPUS_TOKENS if the worker has headroom."),
            )
        messages.insert(0, {"role": "system", "content": _ALIAS_MODES[mode]})
        data["model"] = worker_model
        if "temperature" not in data:
            data["temperature"] = 0.2
        metadata = _metadata(data)
        metadata["shunt_mode"] = mode
        metadata["shunt_corpus_tokens"] = corpus_tokens
        metadata["shunt_worker_model"] = worker_model
        return data

    async def async_post_call_success_hook(self, data, user_api_key_dict, response):
        metadata = data.get("metadata", {}) if isinstance(data, dict) else {}
        if not isinstance(metadata, dict) or "shunt_mode" not in metadata:
            return response
        message = _response_message(response)
        content = _content(message)
        if not content.strip():
            raise HTTPException(
                status_code=502,
                detail=("delegation returned an empty reply from the gateway worker; "
                        "retry the call or switch/route the worker model."),
            )
        mode = metadata["shunt_mode"]
        corpus_tokens = metadata.get("shunt_corpus_tokens", 0)
        worker_model = metadata.get("shunt_worker_model", data.get("model", "?"))
        _set_message_content(
            message,
            content + f" [shunt: ~{corpus_tokens} corpus tokens | delegated to "
            f"{mode}@{worker_model}]",
        )
        return response

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        metadata = _metadata_from_kwargs(kwargs)
        if "shunt_mode" not in metadata:
            return
        usage = _response_usage(response_obj)
        model = metadata.get("shunt_worker_model")
        if not model and isinstance(kwargs, dict):
            model = kwargs.get("model", "?")
        record = {
            "ts": _datetime.datetime.now().isoformat(timespec="seconds"),
            "mode": metadata.get("shunt_mode"),
            "model": model or "?",
            "prompt_tokens": _usage_value(usage, "prompt_tokens", "input_tokens"),
            "completion_tokens": _usage_value(usage, "completion_tokens", "output_tokens"),
            "corpus_tokens": int(metadata.get("shunt_corpus_tokens", 0)),
        }
        path = os.path.expanduser(os.environ.get(
            "SHUNT_LITELLM_STATS_FILE", "~/.litellm/shunt-stats.jsonl"))
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")


handler_instance = ShuntHandler()

