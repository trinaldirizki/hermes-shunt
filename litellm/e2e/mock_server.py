"""Mock OpenAI worker for the shunt LiteLLM lane E2E (localhost only).

POST /v1/chat/completions -> records the request to received.jsonl and
returns a fixed completion. A prompt containing FORCE_EMPTY returns an
empty completion to exercise the 502 path.
"""
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
RECEIVED = os.path.join(ROOT, "received.jsonl")


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        with open(RECEIVED, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(body) + "\n")
        content = "" if "FORCE_EMPTY" in json.dumps(body) else "mock fixed answer"
        response = {
            "id": "mock",
            "object": "chat.completion",
            "model": body.get("model"),
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
        }
        payload = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        pass


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 4123), Handler).serve_forever()
