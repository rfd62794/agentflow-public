# agentflow-free

Native client for free-tier model APIs (OpenRouter, Gemini, Groq): ordered fallback, its own
usage record, its own budget gate. Advisory only — no tool use, no repo writes, no dispatches.

`agentflow_free.client.ask(lane_cfg, prompt, *, kind)` tries `[free].providers` in order,
checks the lane's own budget gate (`[free.limits]`) before each attempt, and records every
call to `<state_dir>/free/usage.jsonl`. Keys resolve env-first, then the install's
`secrets_file` — never from the config file. `agentflow ask --lane free "<prompt>"` is the
human entry point.

Usage rows carry who asked (`caller`, `repo` — labels for the ledger, never a gate) and,
on failure, `error_class`/`http_status`: a provider's error body names the account and can
echo prompt content, so it never lands on a row (the detail persisted for a 429 is redacted
first). `agentflow doctor` warns once a provider's last 20 calls all failed.

See `docs/superpowers/specs/2026-09-24-free-lane.md`.
