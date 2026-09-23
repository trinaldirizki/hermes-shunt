"""E2E runner: LiteLLM proxy + mock worker + shunt callback (localhost only).

Self-contained: builds its workspace under /tmp/shunt-e2e (config, handler
copy, mock server, this check), reusing /tmp/shunt-litellm-venv if present
(creating it on demand). Prints PASS lines per assertion and exits 0 only
when every check holds. Both subprocesses are torn down in finally.

Checks:
  1. shunt/bulk-reader returns the mock answer + [shunt: footer]
  2. the worker received the verbatim BULK_READER system prompt
  3. an empty worker reply surfaces as HTTP 502
  4. the stats JSONL records the delegation
"""
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ROOT = "/tmp/shunt-e2e"
VENV = "/tmp/shunt-litellm-venv"
MASTER = "sk-shunt-e2e-master"
BULK_INSTRUCTIONS = (
    "You are a precise code analyst. Read the provided files and answer the "
    "question concisely. Output structured bullets only. No greetings, no "
    "prose, no preambles, no summaries. Lead every bullet with the exact "
    "name, type, or line number. Use nested bullets for details. Skip "
    "anything the caller did not ask for."
)


def ensure_venv():
    if os.path.isfile(os.path.join(VENV, "bin", "litellm")):
        return VENV + "/bin/python"
    base = shutil.which("python3.11") or shutil.which("python3")
    if base is None:
        raise SystemExit("FAIL: no python3/python3.11 on PATH for the venv")
    subprocess.run([base, "-m", "venv", VENV], check=True)
    subprocess.run([VENV + "/bin/pip", "install", "-q", "litellm", "pytest"],
                   check=True)
    return VENV + "/bin/python"


def post(content, model="shunt/bulk-reader"):
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": content}],
    }).encode()
    req = urllib.request.Request(
        "http://localhost:4199/v1/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {MASTER}",
                 "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def main():
    py = ensure_venv()
    os.makedirs(ROOT, exist_ok=True)
    for name in ("received.jsonl", "stats.jsonl", "litellm.log",
                 "config.yaml", "shunt_litellm.py"):
        try:
            os.remove(os.path.join(ROOT, name))
        except FileNotFoundError:
            pass
    # LiteLLM resolves callback modules relative to the config dir.
    shutil.copy(os.path.join(REPO, "litellm", "shunt_litellm.py"), ROOT)
    shutil.copy(os.path.join(REPO, "litellm", "e2e", "mock_server.py"), ROOT)
    with open(os.path.join(ROOT, "config.yaml"), "w") as f:
        f.write(
            "model_list:\n"
            "  - model_name: shunt/bulk-reader\n"
            "    litellm_params:\n"
            "      model: openai/mock-worker\n"
            "      api_base: http://localhost:4123/v1\n"
            "      api_key: sk-mock\n"
            "  - model_name: shunt/code-writer\n"
            "    litellm_params:\n"
            "      model: openai/mock-worker\n"
            "      api_base: http://localhost:4123/v1\n"
            "      api_key: sk-mock\n"
            "general_settings:\n"
            f"  master_key: {MASTER}\n"
            "litellm_settings:\n"
            "  callbacks:\n"
            "    - shunt_litellm.handler_instance\n"
        )

    mock = subprocess.Popen([py, ROOT + "/mock_server.py"])
    env = os.environ.copy()
    env.update(SHUNT_LITELLM_STATS_FILE=ROOT + "/stats.jsonl", PYTHONPATH=ROOT)
    gateway = subprocess.Popen(
        [VENV + "/bin/litellm", "--config", ROOT + "/config.yaml",
         "--port", "4199"],
        env=env, cwd=ROOT,
        stdout=open(ROOT + "/litellm.log", "w"),
        stderr=subprocess.STDOUT)
    try:
        for _ in range(40):
            try:
                with urllib.request.urlopen(
                        "http://localhost:4199/health/liveliness", timeout=1):
                    break
            except Exception:
                time.sleep(1)
        else:
            print(open(ROOT + "/litellm.log").read())
            raise SystemExit("FAIL: gateway never became healthy")

        status, resp = post('<file path="a.py">print(1)</file>\nQuestion: explain')
        assert status == 200, f"expected 200, got {status}: {resp}"
        content = resp["choices"][0]["message"]["content"]
        assert "mock fixed answer" in content, f"missing answer: {content!r}"
        assert "[shunt:" in content and "corpus tokens" in content, \
            f"missing footer: {content!r}"
        print("PASS 1/4 happy path: answer + [shunt: footer] present")

        rows = [json.loads(x) for x in open(ROOT + "/received.jsonl")]
        first = rows[0]
        assert first["model"] == "mock-worker", f"model: {first['model']!r}"
        system_msgs = [m for m in first["messages"] if m.get("role") == "system"]
        assert system_msgs and system_msgs[0]["content"] == BULK_INSTRUCTIONS, \
            f"system prompt mismatch: {[m.get('content') for m in system_msgs]}"
        print("PASS 2/4 mock received verbatim BULK_READER system prompt")

        status, resp = post("FORCE_EMPTY")
        assert status == 502, f"expected 502, got {status}: {resp}"
        print("PASS 3/4 empty worker reply surfaces as HTTP 502")

        stats = [json.loads(x) for x in open(ROOT + "/stats.jsonl")]
        assert any(s.get("mode") == "bulk-reader" and s.get("corpus_tokens", 0) > 0
                   for s in stats), f"stats: {stats}"
        print("PASS 4/4 stats JSONL records bulk-reader delegation")

        print("E2E: ALL PASS")
    finally:
        gateway.terminate()
        mock.terminate()
        gateway.wait(timeout=10)
        mock.wait(timeout=10)


if __name__ == "__main__":
    main()
