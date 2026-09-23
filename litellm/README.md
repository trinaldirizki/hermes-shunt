hermes-shunt gateway lane (LiteLLM)
====================================

Gateway-side delegation lane for hermes-shunt, as a LiteLLM custom-handler
callback. Clients call the virtual models `shunt/bulk-reader` and
`shunt/code-writer`; the gateway injects the mode system prompt (verbatim
from the Hermes plugin), enforces the corpus guard, appends the usage
footer, and records JSONL stats. Read gating and corpus assembly stay
client-side — the gateway never touches the filesystem.

Verified against LiteLLM 1.102.1 (unit: 13 tests; E2E: mock-worker proxy,
all 4 checks). This is a POC: local-mock verification only, org rollout is
a separate approval.

## What lives where

| Concern | Hermes plugin (client) | LiteLLM callback (gateway) |
|---|---|---|
| Read gate (block >350-line full reads, cumulative gate) | yes | never (tool layer, invisible to gateway) |
| Path validation + corpus assembly | yes | never (files are client-local) |
| Mode system prompts + temperature 0.2 | plugin/modes.py | injected here, verbatim |
| Corpus guard (chars/4, split-the-batch 400) | plugin/delegate.py | enforced here |
| Empty-reply rejection (z.ai quirk) | retry x3 client-side | HTTP 502 here |
| Usage footer | yes | appended here |
| Stats JSONL | ~/.hermes/hermes-shunt-stats.jsonl | ~/.litellm/shunt-stats.jsonl |
| Alias -> worker routing | SHUNT_WORKER_MODEL + trust gates | model_list in proxy config (SSOT) |

Both halves stay independent (owner decision 2026-09-23): the Hermes plugin
is unchanged; other OpenAI-compatible clients use the gateway lane directly.

## Files

- `shunt_litellm.py` — the callback (`ShuntHandler` + `handler_instance`).
  Register: `litellm_settings.callbacks: [shunt_litellm.handler_instance]`.
  Stdlib-only apart from guarded litellm/fastapi imports; importable
  without litellm installed.
- `config.example.yaml` — proxy config: the two aliases as `model_list`
  entries pointing at the real worker deployment, master key from env,
  callback registration.
- `e2e/` — reproducible local verification (mock OpenAI worker on
  localhost:4123, proxy on 4199; no real credentials).

## Design decisions

1. **Routing is config-SSOT.** The alias→worker mapping is a `model_list`
   entry, not an env var rewritten by the hook. The router resolves the
   deployment (with fallbacks/retries/budgets); a hook-side model rewrite
   happens after routing and breaks. If you want a different worker per
   mode, point the two `model_list` entries at different deployments.
2. **No call_type gate.** LiteLLM reports `acompletion` (not `completion`)
   for `/v1/chat/completions` in some versions; gating on call_type
   silently no-ops the lane (this is exactly what bit the first E2E
   attempt). The hook gates structurally instead: model starts with
   `shunt/` AND a messages list exists.
3. **Empty reply → HTTP 502** with retry guidance, gateway-side. This moves
   the z.ai empty-reply handling from every client to one place. Note it
   does not auto-retry: the client (or LiteLLM's own retries/fallbacks)
   retries the alias.
4. **Stats schema matches** plugin/stats.py (`ts/mode/model/prompt_tokens/
   completion_tokens/corpus_tokens`) so the existing weekly CSV snapshot
   tooling keeps working across both stores.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `SHUNT_MAX_CORPUS_TOKENS` | `100000` | Corpus guard limit (chars/4 estimate) |
| `SHUNT_LITELLM_STATS_FILE` | `~/.litellm/shunt-stats.jsonl` | JSONL stats path |
| `SHUNT_DISABLE_HOOK` | unset | `1` = kill-switch: aliases pass through untouched |

## Local verification (POC isolation — localhost only)

```bash
python3 -m venv /tmp/shunt-litellm-venv
/tmp/shunt-litellm-venv/bin/pip install litellm pytest

# unit tests (no network)
cd <repo>
/tmp/shunt-litellm-venv/bin/python -m pytest tests/test_litellm_lane.py -v

# end-to-end against a mock worker
cp litellm/shunt_litellm.py /tmp/  # or run from a dir containing it
/tmp/shunt-litellm-venv/bin/python litellm/e2e/client_check.py
```

The E2E asserts, in order: (1) `shunt/bulk-reader` returns the mock answer
plus the `[shunt: ...]` footer; (2) the worker received the verbatim
BULK_READER system prompt; (3) an empty worker reply surfaces as HTTP 502;
(4) the stats JSONL records the delegation. It prints `E2E: ALL PASS` and
exits 0 only when every check holds; both subprocesses are torn down in
`finally`.

Prerequisites the script assumes: `/tmp/shunt-litellm-venv` exists, and a
copy of `shunt_litellm.py` is importable from the config dir (LiteLLM
resolves callback modules relative to the config file's directory — copy
the handler next to the config, as the script does).

## Rollout notes (org gateway — separate approval)

- Vendor `shunt_litellm.py` on the proxy host or bake it into the proxy
  image; register the callback once in `litellm_settings.callbacks`.
- Add the two alias entries to the org `model_list` pointing at the
  approved worker deployment.
- The callback is fail-open for non-shunt traffic (structural gate returns
  data unchanged) — zero behavior change for existing callers.
- Stats file is host-local JSONL; for org use, ship it to the existing
  weekly snapshot pipeline instead.

## Isolation law

This POC never touches org endpoints. All verification runs against
localhost mocks. Promoting the lane to the org gateway is a separate,
explicitly approved step (owner: gateway admin).
