# AgentFlow

A shared harness for running several coding agents (Claude Code, Devin, and others) against
the same set of repositories without them stepping on each other.

AgentFlow gives every agent one directive queue to work from, supervises headless agent runs,
and runs an unattended loop that reviews finished work, merges only on an exact-head green
test run, and dispatches pre-approved work while nobody is watching.

One codebase, installed per machine. Each install's `agentflow.toml` decides its accounts,
approvers, protected repos and how it notifies. Nothing machine-specific lives in the code.

> Status: a working personal system, published as a reference. Expect sharp edges and
> configuration written for one person's setup. Read `agentflow.example.toml` before
> installing anything.

## Packages

| Package | What it does |
|---|---|
| `packages/queue` | The directive queue and its MCP server: directives as markdown files with a status lifecycle, approval and dispatch |
| `packages/loop` | The unattended tick and the `agentflow` command: janitors, the merge gate, `doctor`, lanes, reports |
| `packages/devin` | Headless Devin supervision |
| `packages/agents` | Agent and persona catalog, pipelines |
| `packages/models` | Model routing and the cheap-first model ladder |
| `packages/free`, `packages/budget` | Free-tier and spend tracking across providers |
| `packages/memory` | Persistent cross-session memory |
| `packages/core` | Shared domain types and config |
| `packages/board`, `packages/web`, `packages/chat` | Status board, web view and chat surface |
| `packages/slack` | Slack notifier |
| `packages/vscode` | Editor extension spike |
| `tools/setup` | First-run install wizard (Go) |

## Quick start

```
uv sync --all-packages
cp agentflow.example.toml agentflow.toml   # then edit accounts, repos, approvers
uv run agentflow doctor
uv run pytest -q -n auto
```

`RULES.md` holds the shared working rules every agent follows: who may approve, merge and
mark work done, and how agents avoid conflicting checkouts.

## Related projects

Smaller pieces of AgentFlow are being published as standalone repos: an exact-head merge
gate, git-backed agent mail, an agent usage ledger, and a model ladder.

## License

MIT. Copyright (c) 2026 Robert Floyd Dugger (RFD IT Services).
