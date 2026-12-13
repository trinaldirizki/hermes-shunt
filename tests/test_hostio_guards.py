"""The plugin must never touch host files behind Hermes's back.

These tests cover the guards that back that rule: a path Hermes refuses is
refused by the shunt, a refused write leaves the target untouched, and the
bridge refuses outright when Hermes core is not importable.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import plugin  # noqa: E402
from plugin import delegate, hostio  # noqa: E402


class StubResult:
    def __init__(self, text, model="worker", usage=None):
        self.text = text
        self.model = model
        self.provider = "test"
        self.usage = usage or {"prompt_tokens": 1, "completion_tokens": 1}


class StubLLM:
    def __init__(self, text="def f():\n    return 1"):
        self.text = text
        self.calls = []

    def complete(self, **kw):
        self.calls.append(kw)
        return StubResult(self.text)


class RecordingCtx:
    def __init__(self, text="def f():\n    return 1"):
        self.llm = StubLLM(text)
        self.tools = {}
        self.hooks = {}
        self.commands = {}
        self.skills = {}

    def register_tool(self, name, toolset, schema, handler, **kw):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}

    def register_hook(self, event, cb):
        self.hooks[event] = cb

    def register_command(self, name, **kw):
        self.commands[name] = kw

    def register_skill(self, name, path):
        self.skills[name] = path


class TestReadGuards(unittest.TestCase):
    def test_validate_paths_refuses_denied_path(self):
        original = hostio.denial
        hostio.denial = lambda p, task_id="default": "protected path"
        try:
            with self.assertRaises(hostio.PolicyRefusal):
                delegate.validate_paths(["/tmp/whatever"])
        finally:
            hostio.denial = original

    def test_assemble_propagates_read_refusal(self):
        def refuse(p, task_id="default"):
            raise hostio.PolicyRefusal(f"refusing to delegate {p}: blocked")

        original = hostio.read_text
        hostio.read_text = refuse
        try:
            with self.assertRaises(hostio.PolicyRefusal):
                delegate.assemble_bulk_message("q", ["/etc/shadow"])
        finally:
            hostio.read_text = original

    def test_core_unavailable_refuses(self):
        """Without Hermes core the bridge refuses instead of falling back to open()."""
        try:
            from agent import file_safety  # noqa: F401
            from tools import file_tools  # noqa: F401
        except Exception:
            pass
        else:
            self.skipTest("Hermes core is importable here; refusal path not reachable")
        with self.assertRaises(hostio.PolicyRefusal):
            hostio._core()


class TestGateGuards(unittest.TestCase):
    def test_gate_skips_paths_hermes_refuses(self):
        ctx = RecordingCtx()
        plugin.register(ctx)
        gate = ctx.hooks["pre_tool_call"]
        big = str(Path(__file__).resolve().parent / "fixtures" / "big351.go")
        original = hostio.denial
        try:
            hostio.denial = lambda p, task_id="default": None
            self.assertIsNotNone(gate("read_file", {"path": big}))
            hostio.denial = lambda p, task_id="default": "blocked"
            self.assertIsNone(gate("read_file", {"path": big}))
        finally:
            hostio.denial = original


class TestWriteGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ref = self.tmp / "ref.py"
        self.ref.write_text("x = 1\n", encoding="utf-8")
        self.target = self.tmp / "out.py"
        self.ctx = RecordingCtx()
        plugin.register(self.ctx)
        self.handler = self.ctx.tools["code_write"]["handler"]

    def test_refused_write_leaves_target_untouched(self):
        def refuse(path, content, task_id="default", session_id=None):
            raise hostio.PolicyRefusal("write refused: stale overwrite")

        original = hostio.write_text
        hostio.write_text = refuse
        try:
            out = self.handler({
                "spec": "make a module",
                "reference": str(self.ref),
                "target": str(self.target),
            })
        finally:
            hostio.write_text = original
        self.assertIn("was not written", out)
        self.assertFalse(self.target.exists())

    def test_write_goes_through_host_bridge(self):
        seen = {}

        def capture(path, content, task_id="default", session_id=None):
            seen["path"] = path
            seen["task_id"] = task_id
            return {"success": True, "resolved_path": path}

        original = hostio.write_text
        hostio.write_text = capture
        try:
            out = self.handler(
                {
                    "spec": "make a module",
                    "reference": str(self.ref),
                    "target": str(self.target),
                },
                task_id="t-42",
            )
        finally:
            hostio.write_text = original
        self.assertEqual(seen["path"], str(self.target))
        self.assertEqual(seen["task_id"], "t-42")
        self.assertIn(str(self.target), out)


if __name__ == "__main__":
    unittest.main()
