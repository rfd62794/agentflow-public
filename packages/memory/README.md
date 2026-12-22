# agentflow-memory

Persistent cross-session memory for this install, ported from `RFD_Memory_MCP`
(import leftovers still live under `docs/imports/rfd_memory_mcp/`). Agents store
facts once and recall them in later sessions; the service keeps them in a single
SQLite file under the install's `state_dir`.

## What memory is for (and what it is not)

- **Memory** is durable, searchable *knowledge*: "repo X builds with `uv run pytest`",
  "Robert prefers small commits". It has keys, layers, history and recall.
- **Notes** (`docs/notes/`) are dated write-ups for humans reading the repo — decisions
  and discoveries, not a query surface.
- **Mailbox** (`docs/MAILBOX.md`) is *messages*: addressed, one-shot, read-once-ish.
  Mail tells an agent something happened; memory tells every future session what is true.

## Tools

An MCP client (headless Claude runs register it as `rfd-memory`) gets:

| tool | what it does |
|---|---|
| `memory_store` | create or update a memory: `key`, `content`, `layer`, optional `source` (overwrites any existing value) |
| `memory_append` | add to an existing memory without overwriting it: `key`, `content`, `layer`, optional `source` (creates the key if it doesn't exist yet) |
| `memory_get` | fetch the full content of one memory by key |
| `memory_forget` / `memory_forget_bulk` | delete one key / a list of keys |
| `memory_recall` | search: keyword (FTS5/BM25) or semantic when embeddings are installed |
| `memory_list` | list memories, optionally filtered by layer |
| `memory_layers` | the configured layers and their descriptions |
| `memory_history` | audit trail for one key |
| `memory_service_info` | version, db path, recall mode, counts |

The same service also serves a small REST surface under `/api`
(`/api/health`, `/api/memories`, `/api/service-info`, ...) on the same port.

## Recall modes

Every `memory_recall` answer carries a `mode` field, and `memory_service_info`
reports `recall_mode`:

- **`"fts"`** — SQLite FTS5 + BM25 keyword search. Always available; no optional
  dependencies. Stores still write the row and its FTS index.
- **`"embeddings"`** — semantic recall via `sentence-transformers`, blended with the
  FTS scores. Only with the optional extra:

```
uv pip install 'agentflow-memory[embeddings]'
```

The package imports and runs fine without it; `embeddings_available()` reports
`False`, embedding rows are simply never written, and recall stays honest
(empty result set when nothing matches — no padding).

## Configuration — `[memory]` in agentflow.toml

```toml
[memory]
db    = "memory.db"                    # relative resolves under [install] state_dir
port  = 8007                           # default
bind  = "127.0.0.1"                    # or this node's tailnet IP - never 0.0.0.0
sse   = "http://127.0.0.1:8007/sse"    # what headless MCP configs register as rfd-memory
log_file = "logs/memory.log"           # relative resolves under state_dir

[memory.layers]                        # name = description; absent -> the built-in four
harness = "how the AgentFlow harness works - conventions, wiring, gotchas"
repos   = "per-repo facts: layout, build/test commands, quirks"
```

With no `[memory]` block the service still runs (cwd-relative `memory.db`,
console-only logging); with `[install] state_dir` present, defaults point under
it. `AGENTFLOW_CONFIG` picks the toml file.

## Running it

```bash
agentflow memory serve            # REST /api/* + MCP SSE on bind:port (blocks)
agentflow memory serve --stdio    # stdio MCP transport instead
uv run agentflow-memory           # console script: stdio transport directly
agentflow install-task memory     # register it as a scheduled task (5-min retry)
```

`agentflow doctor` probes `http://<sse-host>:<port>/api/health` whenever `[memory]`
is configured, and warns when `[features] memory_triage` is on with no service
answering. `Settings.memory_sse` feeds `headless.write_mcp_config` — the headless
server key stays `rfd-memory` for compatibility with existing prompts.

## Importing an old database

```bash
agentflow memory import C:\path\to\old\memory.db [--layer-map old=new,...]
```

Opens the source read-only, copies `memories`/`memory_audit`/`embeddings` rows,
skips keys already present (never overwrites), applies the optional layer
renames, rebuilds the FTS index, and prints the counts.
