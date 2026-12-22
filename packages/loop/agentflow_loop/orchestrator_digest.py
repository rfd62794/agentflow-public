"""`agentflow orchestrator-digest`: one cross-device picture of ongoing,
resolved and remaining work.

Orchestrator_Digest_Directive (2026-10-17): several installs (Laptop, Home
Tower, Tower C, Cleanroom) each run their own sub-swarm and no one
place shows all of it - delegation between devices was done by eyeballing
`swarm_status` and mail. This command is the cheap deterministic picture a
persona could later hold: it gathers THIS install's fresh status document
(`collective.build`), every configured peer's entry
(`collective_peers.peer_statuses`) and the local queue scan (the same
DirectiveInfo rows beat_report's decisions/queue seams read - per-repo
status buckets plus each row's branch and last-touched), then prints five
sections - Devices, Ongoing, Remaining, Resolved, Attention. The picture
itself is orchestrator_digest_model.model; this file owns the reads, the
state file, the render and the exit code.

Rules the directive pins down:

- missing data is never good news: a peer with `doc` None, an `error`, or
  an age over `[collective]`'s stale limit (collective_peers._peer_stale_s)
  renders `<install>: NO STATUS (last seen <ts or never>)` and lands in
  Attention - never as healthy, idle or zero;
- every gather is fail-soft like beat_digest: a source that raises renders
  `<source>: unknown (<error>)` and the run is not quiet;
- the only write is `<state_dir>/orchestrator-digest.json` (tmp + replace)
  and only under `--write` - the default run is a read-only peek and
  `--since` is a peek that never writes. No mail, no queue write, no merge,
  no dispatch anywhere. A run with an `unknown` source never writes the
  baseline either: a partial read (say a failed queue scan's empty Done
  set) must not erase the last full one - the next run would list every
  old Done row as Resolved;
- `NOTHING NEW` (exit 0) when the diff shows no change in Ongoing /
  Resolved / Attention; exit 2 whenever Attention is non-empty so a loop
  can branch without a model.

The state file holds the last seen Done set and a per-device work-state
stamp. For a peer that stamp is its document's `updated_at` (it only moves
on a republish); for THIS install it is the newest directive mtime in the
local scan - this install's own doc is rebuilt on every call, so its
`updated_at` carries no change signal.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import orchestrator_digest_model as model_mod
from agentflow_loop.orchestrator_digest_model import BUCKET_LABELS

STATE_FILE = "orchestrator-digest.json"
NOTHING_NEW = "NOTHING NEW"
CAP = 5                                   # rendered items per section, then "(+N more)"

#: (model name, seams attribute) - a source that raises is `unknown` AND
#: counts as changed, exactly beat_digest's rule: quiet means everything read.
_SOURCES = (("self", "self_doc"), ("peers", "peers"), ("queue", "queue_rows"))


def _state_path(settings) -> Path:
    return Path(settings.state_dir) / STATE_FILE


def _load_state(settings) -> dict | None:
    """None on a missing or corrupt file - a first run prints the last 24 h."""
    try:
        data = json.loads(_state_path(settings).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _save_state(settings, state: dict) -> None:
    path = _state_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


# --- the machine-touching defaults; tests replace this whole namespace ---------


def default_seams(settings) -> SimpleNamespace:
    """The real reads; a test substitutes the namespace and never touches them.
    The workspace scan runs ONCE per bundle: the queue source and the wip
    helpers' own `scan` share the result."""
    from agentflow_loop import collective, collective_peers, wip
    shared = {"rows": None}

    def _scan():
        if shared["rows"] is None:
            from directive_queue_mcp import scanner
            shared["rows"] = scanner.scan_workspace(settings.workspace)
        return shared["rows"]

    wip_seams = wip.default_seams()
    wip_seams.scan = lambda root: _scan()
    return SimpleNamespace(
        self_doc=lambda: collective.build(settings),
        peers=lambda: collective_peers.peer_statuses(settings),
        queue_rows=_scan,
        wip=wip_seams,
        clock=lambda: datetime.now(),
    )


# --- gather -------------------------------------------------------------------


def _gather(seams) -> tuple[dict, dict[str, str]]:
    """{source: value} and {source: "Type: error"}; nothing raises."""
    got, errors = {}, {}
    for name, attr in _SOURCES:
        try:
            got[name] = getattr(seams, attr)()
        except Exception as exc:                                          # noqa: BLE001
            got[name] = None
            errors[name] = f"{type(exc).__name__}: {exc}"
    return got, errors


# --- render -------------------------------------------------------------------


def _cap_lines(items: list[str]) -> list[str]:
    """At most CAP lines from one section, then a single (+N more)."""
    if len(items) <= CAP:
        return items
    return items[:CAP] + [f"(+{len(items) - CAP} more)"]


def _ago(seconds) -> str:
    """`3m ago` / `2h ago` / `1d ago`; 'never' when the stamp cannot be read."""
    if seconds is None:
        return "never"
    s = max(0, int(seconds))
    if s < 3600:
        return f"{s // 60}m ago"
    if s < 86400:
        return f"{s // 3600}h ago"
    return f"{s // 86400}d ago"


def _section(title: str, items: list[str]) -> list[str]:
    body = [f"  {line}" for line in _cap_lines(items)] or ["  none"]
    return [f"{title}:"] + body


def _device_line(d: dict) -> str:
    if d["no_status"]:
        return f"{d['install']}: NO STATUS (last seen {d['last_seen'] or 'never'})"
    label = d["label"] + (f" ({d['role']})" if d.get("role") else "")
    parts = []
    if d.get("head"):
        parts.append(f"head {d['head']}")
    if d.get("behind") is not None:
        parts.append(f"behind {d['behind']}")
    power = f"power {d['power_mode']}"
    if d.get("power_until"):
        power += f" until {d['power_until']}"
    parts.append(power)
    parts.append(f"{d['runs_live']} run" + ("s" if d["runs_live"] != 1 else ""))
    q = [f"{n} {lbl.lower()}" for lbl, n in (d.get("queue") or {}).items() if n]
    parts.append("queue " + (", ".join(q) if q else "empty"))
    if d.get("budget"):
        parts.append(str(d["budget"]))
    if d.get("last_error"):
        parts.append(f"err: {d['last_error']}")
    parts.append(_ago(d.get("age_s")))
    return f"{label}: " + " | ".join(parts)


def _ongoing_line(og: dict) -> str | None:
    bits = []
    for r in og["runs"]:
        tag = str(r.get("agent") or "?")
        if r.get("lane"):
            tag += f"/{r['lane']}"
        bits.append(f"run {r['key']} ({tag}, {_ago(r.get('elapsed_s'))})")
    if og.get("other_runs"):
        bits.append(f"+{og['other_runs']} other-repo run(s)")
    for item in og["in_progress"]:
        extra = [x for x in (item.get("branch"),
                             _ago(item.get("touched_s"))
                             if item.get("touched_s") is not None else None) if x]
        bits.append(f"{item['key']} claimed"
                    + (f" ({', '.join(extra)})" if extra else ""))
    return f"{og['label']}: " + "; ".join(bits) if bits else None


def _render(model: dict) -> list[str]:
    rem = model["remaining"]
    rem_lines = []
    for repo, b in rem["by_repo"].items():
        parts = []
        for lbl in BUCKET_LABELS:
            names = b[lbl]
            if names:
                shown = ", ".join(names[:3]) \
                    + (f" +{len(names) - 3}" if len(names) > 3 else "")
                parts.append(f"{len(names)} {lbl} ({shown})")
        rem_lines.append(f"{repo}: " + ", ".join(parts))
    for row in rem["blocked"]:
        rem_lines.append(f"Blocked {row['repo']}/{row['file']}"
                         + (f" - {row['note'][:80]}" if row.get("note") else ""))
    return (_section("Devices", [_device_line(d) for d in model["devices"]])
            + _section("Ongoing", [x for x in
                                   (_ongoing_line(og) for og in model["ongoing"])
                                   if x])
            + _section("Remaining", rem_lines)
            + _section("Resolved", [f"{r['repo']}/{r['file']}"
                                    for r in model["resolved"]])
            + _section("Attention", list(model["attention"])))


# --- digest / main ------------------------------------------------------------


def digest(settings, seams=None, since: datetime | None = None,
           write: bool = False) -> dict:
    """Gather + model + render; write the baseline only under `write` (and
    never under `since` - a peek). Read-only apart from that one state file."""
    seams = seams or default_seams(settings)
    clock = getattr(seams, "clock", None) or (lambda: datetime.now())
    now = clock()
    if now.tzinfo is not None:
        now = now.astimezone().replace(tzinfo=None)
    if since is not None and since.tzinfo is not None:
        since = since.astimezone().replace(tzinfo=None)

    prior = _load_state(settings)
    got, errors = _gather(seams)
    model = model_mod.model(settings, seams, got, errors, prior, since, now)

    if write and since is None and not model["unknown"]:
        _save_state(settings, {"at": now.isoformat(timespec="seconds"),
                               **model["baseline"]})

    return {"lines": [NOTHING_NEW] if model["nothing_new"] else _render(model),
            "model": model, "nothing_new": model["nothing_new"],
            "attention": model["attention"], "unknown": model["unknown"],
            "first_run": model["first_run"]}


def main(settings, since: str | None = None, json_output: bool = False,
         write: bool = False, seams=None, ntfy: bool = False, opener=None) -> int:
    override = None
    if since:
        try:
            override = datetime.fromisoformat(since)
        except ValueError:
            print(f"orchestrator-digest: --since {since!r} is not an ISO timestamp")
            return 2
    result = digest(settings, seams=seams, since=override, write=write)
    if json_output:
        print(json.dumps(result["model"], indent=1, default=str))
    else:
        print("\n".join(result["lines"]))
    if ntfy and not result["nothing_new"] and result["attention"]:
        # [notify.ntfy]: the Attention section as one message
        from agentflow_loop import notify_ntfy
        notify_ntfy.report_digest(settings, "orchestrator-digest",
                                  list(result["attention"]), opener)
    return 2 if result["attention"] else 0
