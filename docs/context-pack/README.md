# Context pack conventions

`agentflow context pack` serves a deterministic, token-budgeted bundle of four
fixed sections (rules, snapshot, memory, handoff) - spec
`docs/superpowers/specs/2026-10-03-context-pack.md`.

**Layers** (the `[memory] layers` table documents each name; creation rides the
existing memory config path, not this file): `decisions`, `lessons`,
`runbooks`, `incidents`.

**Scopes**: `personal`, `team`, `shared` (`team` is read as `team` -
open question Q4). An item's scope gates which caller sees it; the caller's
scope comes from the install's configuration, never the request.

`seed-lessons.json` is loaded only by an explicit `agentflow context seed
--file ... [--apply]`; entries carry a stable `key`, a `layer`, a `scope` and
a `source`, and the file holds no secrets.
