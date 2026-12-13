"""Isolate ALL tests from the real stats file — handlers under test go
through delegate -> stats.record_call, and without this the default path
(~/.hermes/hermes-shunt-stats.jsonl) gets polluted with stub-model entries.

Also resets R2 cumulative-read state before every test: upstream's bash
hooks are stateless (fresh process per call), so per-test isolation mirrors
the ported semantics and prevents cross-test/cross-module accumulation.
"""

import os
import tempfile

_d = tempfile.mkdtemp(prefix="shunt-test-stats-")
os.environ["SHUNT_STATS_FILE"] = os.path.join(_d, "stats.jsonl")


import sys  # noqa: E402

_tests_dir = os.path.dirname(os.path.abspath(__file__))
_repo = os.path.dirname(_tests_dir)
if _repo not in sys.path:
    sys.path.insert(0, _repo)

import pytest  # noqa: E402

from plugin import hostio, readstate  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_readstate():
    readstate.reset()
    yield
    readstate.reset()


@pytest.fixture(autouse=True)
def _hostio_stand_in(monkeypatch):
    """Stand in for Hermes's file tooling.

    plugin/hostio.py deliberately refuses to touch host files when Hermes core
    is not importable, and a standalone checkout of this repo has no Hermes on
    sys.path. Delegation tests get a plain-file stand-in here; tests that assert
    the guards themselves monkeypatch hostio explicitly.
    """
    from pathlib import Path

    def read_text(path, task_id="default"):
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"file not found or unreadable: {path}")
        return p.read_text(encoding="utf-8", errors="replace")

    def write_text(path, content, task_id="default", session_id=None):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return {"success": True, "resolved_path": str(p.resolve())}

    def denial(path, task_id="default"):
        # Policy denial only: a missing file is a FileNotFoundError, not a refusal.
        return None

    monkeypatch.setattr(hostio, "read_text", read_text)
    monkeypatch.setattr(hostio, "write_text", write_text)
    monkeypatch.setattr(hostio, "denial", denial)
    yield
