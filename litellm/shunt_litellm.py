"""LiteLLM gateway callback for hermes-shunt delegation aliases.

The gateway owns only the delegation lane: clients call the virtual models
``shunt/bulk-reader`` / ``shunt/code-writer`` and this callback injects the
mode system prompt, enforces the corpus guard, appends the usage footer, and
records JSONL stats. Read gating and corpus assembly stay client-side.

Routing doctrine: alias -> worker mapping lives in the proxy ``model_list``
(config is SSOT, org admins already manage it). The callback never rewrites
``data["model"]``: the router resolves the alias deployment before the
provider call, and a hook-side rewrite would race the router.

Semantics ported from the Hermes plugin (plugin/delegate.py, plugin/modes.py
-- Apache-2.0, see NOTICE): verbatim mode instructions, temperature 0.2
default, chars/4 corpus estimate, actionable split-the-batch error, and the
usage footer format.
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
_ALIAS_PREFIX = "shunt/"

# Guard default mirrors plugin/config.py DEFAULT_MAX_CORPUS_TOKENS.
_DEFAULT_MAX_CORPUS_TOKENS = 100_000


def _disabled() -> bool:
    """Kill-switch parity with the client plugin (SHUNT_DISABLE_HOOK=1)."""
    return os.environ.get("SHUNT_DISABLE_HOOK", "") == "1"


def _max_corpus_tokens() -> int:
    raw = os.environ.get("SHUNT_MAX_CORPUS_TOKENS", "")
    try:
        return int(raw) if raw.strip() else _DEFAULT_MAX_CORPUS_TOKENS
    except ValueError:
        return _DEFAULT_MAX_CORPUS_TOKENS  # garbage falls back, as client


def _messages(data: dict[str, Any]) -> list[Any] | None:
    messages = data.get("messages")
    return messages if isinstance(messages, list) else None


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


def _response_model(response: Any) -> str:
    value = response.get("model") if isinstance(response, dict) else getattr(response, "model", None)
    return value if isinstance(value, str) and value else "?"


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


def _alias_mode(data: dict[str, Any]) -> str | None:
    """Structural gate: a shunt call is 'model starts with shunt/ AND has a
    messages list'. Deliberately not gated on call_type -- the proxy reports
    'acompletion' for /v1/chat/completions in some versions, 'completion' in
    others, and gating on it silently no-ops the whole lane."""
    model = data.get("model")
    if not isinstance(model, str) or not model.startswith(_ALIAS_PREFIX):
        return None
    if _messages(data) is None:
        return None
    mode = model.removeprefix(_ALIAS_PREFIX)
    return mode if mode in _ALIAS_MODES else None


class ShuntHandler(CustomLogger):
    """Augment shunt alias calls; never touches non-shunt traffic."""

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        if _disabled() or not isinstance(data, dict):
            return data
        mode = _alias_mode(data)
        if mode is None:
            return data
        messages = _messages(data)
        if messages is None:  # unreachable: _alias_mode verified a list exists
            return data
        corpus = "".join(_content(message) for message in messages
                         if (message.get("role") if isinstance(message, dict)
                             else getattr(message, "role", None)) == "user")
        corpus_tokens = len(corpus) // 4
        max_tokens = _max_corpus_tokens()
        if corpus_tokens > max_tokens:
            raise HTTPException(
                status_code=400,
                detail=(f"corpus ≈{corpus_tokens} tokens exceeds the worker limit "
                        f"({max_tokens}). split the batch into smaller calls or "
                        "raise SHUNT_MAX_CORPUS_TOKENS if the worker has headroom."),
            )
        messages.insert(0, {"role": "system", "content": _ALIAS_MODES[mode]})
        if "temperature" not in data:
            data["temperature"] = 0.2
        metadata = _metadata(data)
        metadata["shunt_mode"] = mode
        metadata["shunt_corpus_tokens"] = corpus_tokens
        return data

    async def async_post_call_success_hook(self, data, user_api_key_dict, response):
        metadata = data.get("metadata", {}) if isinstance(data, dict) else {}
        if not isinstance(metadata, dict) or "shunt_mode" not in metadata:
            return response
        message = _response_message(response)
        content = _content(message)
        if not content.strip():
            # z.ai empty-reply quirk, enforced gateway-side for every client.
            raise HTTPException(
                status_code=502,
                detail=("delegation returned an empty reply from the gateway worker; "
                        "retry the call or switch/route the worker model."),
            )
        mode = metadata["shunt_mode"]
        corpus_tokens = metadata.get("shunt_corpus_tokens", 0)
        worker_model = _response_model(response)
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
        record = {
            "ts": _datetime.datetime.now().isoformat(timespec="seconds"),
            "mode": metadata.get("shunt_mode"),
            "model": _response_model(response_obj) or "?",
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
