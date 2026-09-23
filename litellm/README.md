hermes-shunt gateway lane
==========================

Gateway-side LiteLLM routing for hermes-shunt delegation calls. The client
continues to decide what should be delegated and assembles the file corpus;
the LiteLLM gateway owns the worker-model route, callbacks, and usage stats.

This lane is a POC. Local mock verification is supported; organization-wide
rollout requires separate approval.

## Client-side versus gateway-side

| Concern | Client-side | Gateway-side |
|---|---|---|
| Read gate | Blocks large full-file reads and redirects the model to delegation | Not responsible |
| Path validation | Validates requested paths | Not responsible |
| Corpus assembly | Reads files and builds the file-wrapped corpus and question | Receives the assembled delegation request |
| Delegation mode | Selects `bulk-reader` or `code-writer` | Routes the corresponding virtual alias |
| Worker model | Requests a delegation route | Selects the configured LiteLLM backend model |
| Retry and timeout policy | Handles the delegation call contract | Applies gateway and provider limits |
| Usage accounting | Records client-side avoided-context metrics | Records worker usage through LiteLLM callbacks |
| Returned answer | Adds the worker answer to the orchestrator context | Returns the provider response |

The corpus must not be assembled by the gateway. The client sends the
delegation prompt to one of these virtual aliases:

| Virtual alias | Use |
|---|---|
| `shunt/bulk-reader` | Summarize or answer questions about an assembled file corpus |
| `shunt/code-writer` | Generate boilerplate or a narrowly scoped implementation from an assembled corpus |

## Request flow

orchestrator
  -> client read gate
  -> client path validation and corpus assembly
  -> LiteLLM alias: shunt/bulk-reader or shunt/code-writer
  -> worker model
  -> concise answer
  -> orchestrator context

The gateway sees the delegation request, not the original filesystem access.
Filesystem permissions, path allow-rules, and corpus construction remain
client responsibilities.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `SHUNT_BULK_MODEL` | `deepseek-chat` | Backend model for `shunt/bulk-reader` |
| `SHUNT_WRITE_MODEL` | `deepseek-chat` | Backend model for `shunt/code-writer` |
| `SHUNT_MAX_CORPUS_TOKENS` | `100000` | Maximum estimated assembled-corpus size accepted by the lane |
| `SHUNT_LITELLM_STATS_FILE` | `~/.litellm/shunt-stats.jsonl` | JSONL destination for gateway-side delegation usage records |

Environment variables configure the route targets; they do not move corpus
assembly into the gateway. The client must enforce the same corpus limit before
making the request.

## LiteLLM model aliases

Example `litellm.yaml`:

model_list:
  - model_name: shunt/bulk-reader
    litellm_params:
      model: os.environ/SHUNT_BULK_MODEL
      api_key: os.environ/DEEPSEEK_API_KEY

  - model_name: shunt/code-writer
    litellm_params:
      model: os.environ/SHUNT_WRITE_MODEL
      api_key: os.environ/DEEPSEEK_API_KEY

general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
  callbacks:
    - shunt_stats

The exact provider prefix and credentials depend on the deployment. Keep the
virtual aliases stable so clients do not need provider-specific configuration.

## Callback configuration reference

Configure the LiteLLM callback through the gateway's normal callback
mechanism. The callback should:

- record only delegation calls using the `shunt/` aliases;
- write one JSON object per completed call to
  `SHUNT_LITELLM_STATS_FILE`;
- record the alias, resolved model, provider, status, latency, prompt tokens,
  completion tokens, and total tokens;
- avoid recording file contents, assembled corpus text, API keys, or full
  prompts;
- flush records so a process interruption does not lose completed calls.

A callback entry may be registered by name when the callback is installed in
the gateway environment:

general_settings:
  callbacks:
    - shunt_stats

For a Python callback implementation, use LiteLLM's supported custom callback
registration and configure the resulting callback name in the same
`general_settings.callbacks` list. The callback must treat the stats path as
configuration, expand `~` for the gateway user, create parent directories,
and append rather than replace the JSONL file.

A minimal record shape is:

{"alias":"shunt/bulk-reader","model":"deepseek-chat","status":"success","prompt_tokens":9320,"completion_tokens":899,"total_tokens":10219}

## Local verification

Local verification is mock-only. Do not point this procedure at production
provider credentials or organization traffic.

Start a local LiteLLM proxy with mock or test-provider credentials:

export SHUNT_BULK_MODEL=deepseek-chat
export SHUNT_WRITE_MODEL=deepseek-chat
export SHUNT_MAX_CORPUS_TOKENS=100000
export SHUNT_LITELLM_STATS_FILE="$HOME/.litellm/shunt-stats.jsonl"

litellm --config litellm.yaml --port 4000

Verify the aliases are exposed:

curl -s http://127.0.0.1:4000/v1/models \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY"

Send a small assembled-corpus request to each lane:

curl -s http://127.0.0.1:4000/v1/chat/completions \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "shunt/bulk-reader",
    "messages": [
      {
        "role": "user",
        "content": "Question: list the exported functions.\n\n<file path=\"fixture.ts\">\nexport function one() {}\nexport function two() {}\n</file>"
      }
    ]
  }'

curl -s http://127.0.0.1:4000/v1/chat/completions \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "shunt/code-writer",
    "messages": [
      {
        "role": "user",
        "content": "Implement the requested module using this assembled pattern corpus:\n\n<file path=\"pattern.ts\">\nexport function existing() {}\n</file>"
      }
    ]
  }'

Confirm that the callback appended successful records:

tail -n  syd "$SHUNT_LITELLM_STATS_FILE"

The local check passes only when both aliases return a response and the stats
file contains usage records without prompt or corpus contents.

## Isolation and rollout

This POC is isolated to local mock verification only. It must not be enabled
for organization traffic, shared gateways, or production credentials without
separate approval.

Before any approved rollout, review the provider allow-list, callback data
handling, retention policy, gateway authentication, rate limits, and corpus
size limits. Client-side read gates and corpus assembly must remain enabled;
the gateway lane is not a replacement for those controls.