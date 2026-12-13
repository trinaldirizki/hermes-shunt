"""Bridge to Hermes's own file tooling — the plugin never opens host paths.

Hermes's file tools apply protected-path policy, redaction and backend
selection (local shell, container, SSH, sandbox), and its write tool refuses a
whole-file overwrite of content the agent never read or that changed since.
The shunt hands file contents to a model and writes generated code, so it must
not bypass any of that: when the tooling cannot be imported we refuse the
delegation instead of falling back to a plain ``open()``.
"""

from __future__ import annotations

import json
from typing import Any


class PolicyRefusal(RuntimeError):
    """Hermes's own file guards refused the operation (or were unavailable)."""


def _core():
    """Hermes file tooling, or a refusal when it cannot be imported."""
    try:
        from agent import file_safety  # noqa: PLC0415 - lazy: only exists inside Hermes
        from tools import file_tools  # noqa: PLC0415
    except Exception as exc:  # ImportError and any import-time failure
        raise PolicyRefusal(
            f"Hermes file tooling is unavailable ({exc}); refusing to read or "
            "write host files directly."
        ) from exc
    return file_tools, file_safety


def denial(path: str, task_id: str = "default") -> str | None:
    """Why Hermes would refuse this path, or ``None`` when it is allowed."""
    file_tools, file_safety = _core()
    resolved = file_tools._resolve_or_none(path, task_id) or path
    return file_safety.get_read_block_error(resolved) or file_tools._check_sensitive_path(
        resolved, task_id
    )


def read_text(path: str, task_id: str = "default") -> str:
    """Whole-file text through Hermes's policy-checked, backend-aware reader."""
    file_tools, _ = _core()
    refusal = denial(path, task_id)
    if refusal:
        raise PolicyRefusal(f"refusing to delegate {path}: {refusal}")
    resolved = file_tools._resolve_or_none(path, task_id) or path
    result = file_tools._get_file_ops(task_id).read_file_raw(resolved)
    error = getattr(result, "error", None)
    if error or getattr(result, "not_found", False):
        raise FileNotFoundError(f"file not found or unreadable: {path}")
    if getattr(result, "is_binary", False):
        raise PolicyRefusal(f"refusing to delegate {path}: binary file")
    content = getattr(result, "content", None)
    if content is None:
        raise PolicyRefusal(f"refusing to delegate {path}: no content returned")
    return content


def write_text(
    path: str, content: str, task_id: str = "default", session_id: str | None = None
) -> dict[str, Any]:
    """Write through Hermes's write tool: approval, protected paths and the
    stale-overwrite refusal all apply. Raises ``PolicyRefusal`` on refusal."""
    file_tools, _ = _core()
    raw = file_tools.write_file_tool(
        path, content, task_id=task_id, session_id=session_id
    )
    try:
        result = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise PolicyRefusal(f"write refused: {raw}") from exc
    if not isinstance(result, dict):
        raise PolicyRefusal(f"write refused: {raw}")
    if result.get("error"):
        raise PolicyRefusal(str(result["error"]))
    return result
