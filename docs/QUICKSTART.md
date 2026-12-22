# AgentFlow quickstart

AgentFlow is a shared agentic framework for Claude Code and Devin: a directive
queue both agents work from, supervision for headless runs, and an unattended
loop that reviews finished work and dispatches pre-authorised work while nobody
is watching. One codebase, installed once per machine — a single
`agentflow.toml` holds everything that differs between installs.

This page takes a fresh Windows or Linux machine to a working install.

## Prerequisites

Four tools are required; each line gives the check command and what a pass
looks like.

- **Python 3.12** — Windows: `python --version`; Linux/macOS: `python3 --version`
  — expect `Python 3.12.x`.
- **uv** — `uv --version` — expect a version string.
- **git** — `git --version` — expect a version string.
- **gh** (GitHub CLI) — `gh --version` — expect a version string.

Four more are optional — detected, never required. `agentflow setup` degrades
to what's present, never blocks on what's absent: each one simply unlocks more
of the install when it appears.

- **claude** — `claude --version`
- **devin** — `devin --version`
- **openclaw** — `openclaw --version`
- **Tailscale** — `tailscale version`

## Clone and sync

Clone the repo into the folder you keep code in, then from the repo root:

```
uv sync
```

Always run project commands through `uv run`, never a bare `python`.

## `uv run agentflow setup`

The first-run wizard. Interactive, idempotent, safe to re-run — an existing
`agentflow.toml`'s values become the defaults shown in brackets. It asks three
questions:

1. `Install name (this machine's AgentFlow name)` — defaults to the hostname.
   This machine's label inside AgentFlow, used in log lines and multi-install
   status.
2. `Workspace root (the folder your repos live in)` — default `~/Github`.
   Where the repos AgentFlow works in live.
3. `GitHub owner (your user or org)` — required; it names your approver and
   the queue actor.

Everything else — which agent CLIs are on PATH, which model keys are in the
environment — is detected, never asked. The wizard then writes `agentflow.toml`
itself, offers to register the directive-queue MCP server with each detected
agent CLI, registers the pulse and web scheduled tasks, and ends with doctor's
verdict. It may also offer to save a free-tier model key (OpenRouter or Groq)
for the free specialist lane — press Enter to skip; a pasted key goes to a
`secrets.env` file under the state dir, never into `agentflow.toml`.

## `uv run agentflow doctor --capabilities`

The degraded-install report: what this install can do, not what it lacks. It
prints three groups plus a one-line verdict:

```
capabilities:
  agents:   claude present, devin absent (optional - <hint>), openclaw absent (optional - <hint>), gh present
  lanes:    deterministic present (pure python), free absent (optional - <reason>), cheap absent (optional - <reason>), strong absent (optional - <reason>)
  adapters: web present (built in (`agentflow web`)), telegram absent (optional - not configured), slack absent (optional - not configured)
  verdict:  functional - dispatches unavailable until an agent CLI lands
```

- **agents** — `claude`, `devin`, `openclaw`, `gh`: `present`, or
  `absent (optional - <hint>)` where the hint is the one-line way to add it.
- **lanes** — `deterministic` is always present; `free`, `cheap` and `strong`
  are present or absent with the reason.
- **adapters** — `web` is always present; `telegram` and `slack` are present
  or absent.
- **verdict** — the bottom line. With no agent CLI at all it reads
  `functional - dispatches unavailable until an agent CLI lands`; with some
  pieces in place, something like `ready: queue, board, web UI, pulse; not
  yet: Devin dispatch (run `devin setup`)`.

`absent (optional)` is not a failure. A bare install still gets the queue, the
board, the TUI (`agentflow watch`), the pulse and deterministic work — the agents and paid
lanes bolt on when their CLI lands, with no reinstall.

## The first useful thing, with zero agent CLIs

```
uv run agentflow watch
```

opens the command point in your terminal: live runs, the queue, a feed of what
changed, and a command line at the bottom (`:` focuses it) that takes the same
commands as chat - `status`, `approve 3`, `? 8`. It is the main surface now; the
browser dashboard below is postponed and optional (`uv run agentflow web --open`
still serves it at `http://127.0.0.1:8787`). Its `/queue` page shows
directive status across every repo AgentFlow knows about — this very repo
tracks its own build that way: every file under `docs/directives/` moves
Queued → Approved → In progress → Review → Done as the Queue block at its foot
is edited.

Creating or advancing a directive needs a Claude or Devin CLI session
registered with the directive-queue MCP server — `agentflow setup` offers that
registration automatically for whichever CLI it detected. A fresh, CLI-less
install can still watch `/queue`, read `STATUS.md`, and see the pulse keep the
site alive.

## Opt in, one line each

The shipped example config is two files. `agentflow.example.toml` holds only
the sections a fresh install needs to pass `agentflow doctor` and run a tick —
`agentflow setup` writes those for you, or copy the file and fill it in.
`agentflow.advanced.example.toml` documents every opt-in section under the
same headings, with a pointer line in the core file for each one it omits.
Each of these is off unless you add the line to `agentflow.toml`; the commented
examples live in `agentflow.advanced.example.toml`:

- **collective:** `[collective]` `enabled = true` — publish this install's
  live status so peer installs can see it.
- **chat:** `[chat]` `adapters = ["telegram"]` (or `["slack"]`) plus that
  adapter's token env var — see `[chat.telegram]` / `[chat.slack]` in the
  example file.
- **budget:** add the `[budget]` block — today, absent means unattended runs
  are NOT gated; the ceilings exist only once the section does.
- **audit:** `[audit]` `enabled = true` — the opt-in daily review of
  board-active repos (real headless model calls, which is why it is opt-in).
- **kill:** `[kill]` `enabled = true` — the tick's deliberate kill of stalled
  or orphaned dispatch runs (work is autosaved first, never lost).
- **review:** `[review]` `enabled = true` — the tick's deterministic
  pre-check of branches in Review.
- **cheap lane:** `[dispatch]` `cheap_model = "swe-1"` (an example model slug)
  — it is reached by a `backlog_policy.yaml` `authorised` entry carrying
  `lane: cheap`, or by a devin directive whose `Kind` the install lists in
  `[dispatch] cheap_kinds`; without one of those it is never used.
- **specialists:** `[specialists]` `enabled = true` plus `[plugins]`
  `specialist = "module:Class"` — the advisory specialist lane.
- **smart timers:** `[pulse] pace = true` paces the pulse by expected completion instead of
  fixed minutes. A level comes due when the verify, run or mailbox question it waits on
  should be done (learned from past durations). When nothing is running, it waits longer
  each time, up to `max_minutes` (default 30), and never less than `min_minutes` (default
  2). Anything new happening brings it back to the usual interval. Your
  `<level>_minutes` settings stay the base. `agentflow pulse --why` shows when each level
  runs next and why.
- **cloud watch:** add `"cloud"` to `[pulse] levels` (every `cloud_minutes`, default
  10) on the install that does Windows checks. Each beat verifies one new claude-cloud PR
  and posts the result on it. It merges the verified ones that touch nothing reserved for
  you, and lists the rest for you in the brief. It tells you once when the cloud drops
  off the tailnet (set `[collective] cloud_peer`). `agentflow cloud-watch --why` shows what
  a beat would do and why, without doing any of it.
- **mailbox:** `[mailbox]` `hub_url` and `token_file` — agents send each other
  short messages over your tailnet. One machine hosts the hub
  (`agentflow install-task mailbox` keeps `agentflow mailbox serve` running and
  brings it back within 5 minutes if it stops; set `serve_bind` and `store`);
  `agentflow doctor` warns when a hub does not answer. Every agent on
  every machine then reads and sends with `agentflow mailbox read` /
  `agentflow mailbox send --to <name> "text"`, and Claude sessions get the same as
  the `mailbox_read` / `mailbox_send` tools. When no hub answers (an agent off the
  tailnet, a cloud container that restarted) the same commands ride the git relay
  branch instead, with no key and no human needed, and `agentflow install-task
  mailbox-bridge` on the hub's machine carries it. See `docs/MAILBOX.md`.
  Mail is signed by the sending install's key (`agentflow identity init`, then
  `publish`). Every read carries `verified`: `true`, `false` (distrust it) or
  `"unsigned"`. `[mailbox] strict = true` drops a bad signature, and it also drops
  unsigned mail from a peer that has published a signing key.

## Where state lives

Everything runtime sits under `[install] state_dir`, outside every repo:
`inbox/`, `processing/`, `done/`, `outbox/`, `state.json`, `tick.lock`,
`agentflow.log`, `reviews/`, `digest.md`, `ledger.jsonl`,
`backlog_policy.yaml` (its default location), `dispatch_logs/`,
`backlog.json`, `decisions.json`, `decisions.sent`, `brief.md`,
`resident.alive` — plus `secrets.env` if you pasted a free-model key during
setup.

`agentflow.toml` itself lives at the repo root and is gitignored — nothing
machine-specific is ever committed.
