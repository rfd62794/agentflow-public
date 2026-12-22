"""Autopilot: Robert's signed, expiring, named grants above the self-propel defaults.

docs/superpowers/specs/2026-09-24-autopilot-mode.md - phase 1: the record, the CLI
verbs and the doctor finding. Nothing reads a grant yet (the gates named in the spec
are phase 2, a separate directive): this module is deliberately inert-but-correct, so
it can be reviewed and tested with zero risk to any gate that is live.

One file per setter, `docs/autopilot/<install>.toml`, committed to main so a peer
verifies it first-hand (`identity.signers`, `docs/identity/<install>.pub.sign`)
instead of trusting a relayed message:

    set_by  = "personal-laptop"
    since   = "2026-09-24T22:40:00-04:00"
    until   = "2026-09-25T07:00:00-04:00"
    grants  = ["safe_merges", "done_marks", "delegate_approvals", "named_dependency_prs"]
    sig     = "<base64 Ed25519 signature over canonical() of the four fields above>"

`until` expiry is a read-time check (power.py's `_expired` shape), never a timer.
`on`/`off` are Robert-only, gated on queue_block.HUMAN_ACTORS the way `mark_done`
actually enforces it - not power.set_mode's convention-only "Robert-only" (spec fact
#2) - and they take no `robert-claude-*` prefix shortcut: this is the function that
GRANTS the prefix's widened powers, so it is not itself widened by the same rule.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from agentflow_loop import power

RECORD_DIR = Path("docs") / "autopilot"

# A2 - the closed catalogue; no other grant name is ever valid.
CATALOGUE = ("safe_merges", "done_marks", "delegate_approvals", "named_dependency_prs",
             "concurrency_trial", "tower_config")

# A status-log or brief line timestamp: "2026-09-28 15:00" or the ISO "T" form.
_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})")


class AutopilotError(ValueError):
    """A refused `on`/`off` - cli.py prints it to stderr and exits 2, the same shape
    power's ValueError uses."""


@dataclass(frozen=True)
class AutopilotState:
    set_by: str
    since: datetime
    until: datetime
    grants: tuple[str, ...]


def _repo(repo: Path | None) -> Path:
    if repo is not None:
        return Path(repo)
    from agentflow_loop.config import REPO_ROOT
    return REPO_ROOT


def _record_path(repo: Path, setter: str) -> Path:
    return Path(repo) / RECORD_DIR / f"{setter}.toml"


def _parse_dt(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def canonical(record: dict) -> bytes:
    """The signed bytes: the set_by/since/until/grants fields in sorted key order, one
    value per line - the same join shape as identity.canonical, whose own field list is
    mail-specific and is deliberately not reused. `sig` never signs itself. A bare TOML
    datetime normalizes to its isoformat so it signs identically to the quoted string."""
    grants = record.get("grants")
    grants_json = json.dumps(list(grants)) if isinstance(grants, (list, tuple)) \
        else json.dumps([] if grants is None else grants)
    fields = {"grants": grants_json,
              "set_by": record.get("set_by", ""),
              "since": record.get("since", ""),
              "until": record.get("until", "")}
    return "\n".join(v.isoformat() if isinstance(v, datetime) else str(v)
                     for v in (fields[k] for k in sorted(fields))).encode("utf-8")


def _render(record: dict) -> str:
    """The TOML text, written by hand: uv.lock carries no TOML writer (checked
    2026-09-28), and six fixed lines need no dependency. set_by is an install name and
    grants are CATALOGUE names, so nothing here can carry a quote or a backslash."""
    grants = ", ".join(f'"{g}"' for g in record["grants"])
    return (f'set_by  = "{record["set_by"]}"\n'
            f'since   = "{record["since"]}"\n'
            f'until   = "{record["until"]}"\n'
            f'grants  = [{grants}]\n'
            f'sig     = "{record["sig"]}"\n')


def read_record(repo: Path, setter: str) -> dict | None:
    """docs/autopilot/<setter>.toml parsed, or None on any read/parse failure."""
    try:
        data = tomllib.loads(_record_path(repo, setter).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _verify(record: dict | None, repo: Path, *,
            now: datetime | None = None) -> tuple[AutopilotState | None, str]:
    """(state, reason): the verified record, or None with why - "unsigned", "bad
    signature", "expired" or "unreadable" (doctor's finding reports the word). The
    signature is checked before expiry: a record that does not authenticate never gets
    to claim it merely lapsed. Every CATALOGUE-invalid grant name is silently dropped,
    never a reason to distrust the rest of the record."""
    if not isinstance(record, dict):
        return None, "unreadable"
    set_by = str(record.get("set_by") or "")
    since = _parse_dt(record.get("since"))
    until = _parse_dt(record.get("until"))
    if not set_by or since is None or until is None:
        return None, "unreadable"
    from directive_queue_mcp import identity
    try:
        keys = identity.signers(Path(repo)).get(set_by) or []
    except Exception:                                                    # noqa: BLE001
        keys = []
    sig = record.get("sig")
    if not sig or not keys:
        return None, "unsigned"
    if not any(identity.verify(canonical(record), str(sig), key) for key in keys):
        return None, "bad signature"
    if power._expired(until, now or datetime.now().astimezone()):
        return None, "expired"
    raw = record.get("grants")
    grants = tuple(g for g in raw if g in CATALOGUE) \
        if isinstance(raw, (list, tuple)) else ()
    return AutopilotState(set_by=set_by, since=since, until=until, grants=grants), "ok"


def verify_record(record: dict, repo: Path, *,
                  now: datetime | None = None) -> AutopilotState | None:
    """The record's verified state or None - _verify carries the reason for callers
    (doctor) that need it; the public contract stays a plain AutopilotState | None."""
    state, _ = _verify(record, repo, now=now)
    return state


def records(repo: Path | None = None, *, now: datetime | None = None) -> list[tuple[str, AutopilotState | None, str]]:
    """Every docs/autopilot/*.toml as (setter, state-or-None, reason). A1 allows more
    than one setter having written a record - the caller (doctor) warns on more than
    one ACTIVE record rather than pretending a second file does not exist."""
    out = []
    for f in sorted((_repo(repo) / RECORD_DIR).glob("*.toml")):
        state, reason = _verify(read_record(_repo(repo), f.stem), _repo(repo), now=now)
        out.append((f.stem, state, reason))
    return out


def active(grant: str, *, repo: Path | None = None,
           now: datetime | None = None) -> AutopilotState | None:
    """The ONE call every gate (phase 2) and every peer's config applier makes: the
    verified, unexpired record that grants `grant` by name, or None. Never raises - a
    missing file, an unparseable record, a bad signature and an expired `until` all
    read as "no grant", i.e. exactly the self-propel defaults (A4)."""
    try:
        for _setter, state, _reason in records(repo, now=now):
            if state is not None and grant in state.grants:
                return state
    except Exception:                                                    # noqa: BLE001
        return None
    return None


def _sign_and_write(path: Path, record: dict, settings) -> Path:
    """Sign the record with this install's own Ed25519 key and write the file
    atomically (tmp + os.replace, power.set_mode's shape); return the path. The caller
    commits it - nothing here calls git, the same contract identity.publish keeps."""
    from directive_queue_mcp import identity
    try:
        sign_key = identity.paths(settings.state_dir, settings.name).sign_key
        record = dict(record, sig=identity.sign(canonical(record), sign_key))
    except identity.IdentityError as exc:
        raise AutopilotError(f"cannot sign the record: {exc}") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(_render(record), encoding="utf-8")
    os.replace(tmp, path)
    return path


def _check_actor(actor: str, verb: str) -> None:
    from directive_queue_mcp import queue_block as qb
    if actor not in qb.HUMAN_ACTORS:
        raise AutopilotError(f"autopilot records are Robert's to {verb}; "
                             f"actor {actor!r} cannot - no prefix rule widens this gate")


def on(settings, until: datetime, grants: tuple[str, ...], *, actor: str,
       now: datetime | None = None, repo: Path | None = None) -> Path:
    """Write and sign docs/autopilot/<install>.toml for this install; return the path.

    Refuses (AutopilotError) before writing when the actor is not in
    queue_block.HUMAN_ACTORS, when any grant name is outside CATALOGUE, or when `until`
    is not strictly after now."""
    _check_actor(actor, "set")
    bad = [g for g in grants if g not in CATALOGUE]
    if bad:
        raise AutopilotError(f"grant {bad[0]!r} is not in the catalogue "
                             f"({', '.join(CATALOGUE)}); nothing else is grantable")
    if not grants:
        raise AutopilotError("no grants named - a record that grants nothing is not written")
    now = now or datetime.now().astimezone()
    until = until.astimezone() if until.tzinfo is None else until
    if power._expired(until, now):
        raise AutopilotError(f"until {until.isoformat()} is not in the future")
    record = {"set_by": settings.name, "since": now.isoformat(),
              "until": until.isoformat(), "grants": [str(g) for g in grants]}
    return _sign_and_write(_record_path(_repo(repo), settings.name), record, settings)


def off(settings, *, actor: str, now: datetime | None = None,
        repo: Path | None = None) -> Path:
    """Close this install's own record early: rewrite it with until=now, re-signed;
    return the path. Same actor gate as on(). A clear AutopilotError - never a crash -
    when this install has no active record to close."""
    _check_actor(actor, "close")
    repo = _repo(repo)
    now = now or datetime.now().astimezone()
    record = read_record(repo, settings.name)
    state, reason = _verify(record, repo, now=now)
    if state is None:
        raise AutopilotError(f"no active autopilot record for {settings.name} to close"
                             + (f" (the record on disk: {reason})" if record is not None else ""))
    record = {k: v for k, v in record.items() if k != "sig"}
    record["until"] = now.isoformat()
    return _sign_and_write(_record_path(repo, settings.name), record, settings)


def status_line(repo: Path | None = None, now: datetime | None = None) -> str:
    """`autopilot=off`, or `autopilot=on until=07:00 set_by=personal-laptop
    grants=safe_merges,done_marks` - power.status_line's shape, for the `agentflow
    power`/`autopilot status` readouts and oversight.py's power feed. With more than
    one setter active the first verified record is shown; doctor names the conflict."""
    try:
        states = [s for _name, s, _r in records(repo, now=now) if s is not None]
    except Exception:                                                    # noqa: BLE001
        states = []
    if not states:
        return "autopilot=off"
    st = states[0]
    return (f"autopilot=on until={power.clock(st.until.isoformat())} "
            f"set_by={st.set_by} grants={','.join(st.grants)}")


def _line_ts(line: str) -> datetime | None:
    m = _TS_RE.search(line)
    if not m:
        return None
    try:
        return datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M")
    except ValueError:
        return None


def report(repo: Path | None = None, since: datetime | None = None, *,
           workspace: Path | None = None, brief_path: Path | None = None,
           now: datetime | None = None) -> str:
    """Every `autopilot:<grant>` action since the earliest record's `since` (or the
    passed `since`): queue status-log lines plus shared-brief lines, one per action,
    oldest first - A6's morning summary, with no third store. An empty result says so
    outright, merge_ready.render's "nothing to do" convention."""
    repo = _repo(repo)
    if since is None:
        # The window opens at the earliest AUTHENTIC record's `since` (active or
        # expired - "recently-expired" per the spec is just a record whose sig
        # still verifies but whose until passed). A forged or unsigned record's
        # claimed since never widens what the report covers.
        candidates = []
        for f in sorted((repo / RECORD_DIR).glob("*.toml")):
            rec = read_record(repo, f.stem)
            _state, reason = _verify(rec, repo, now=now)
            if reason in ("ok", "expired"):
                started = _parse_dt(rec.get("since"))
                if started is not None:
                    candidates.append(started)
        since = min(candidates) if candidates else None
    bound = since.replace(tzinfo=None) if since is not None else None
    lines: list[str] = []
    try:
        from directive_queue_mcp import scanner
        ws = Path(workspace) if workspace is not None else repo.parent
        for d in scanner.scan_workspace(ws):
            lines.extend(e for e in d.queue_log if "autopilot:" in e)
    except Exception:                                                    # noqa: BLE001
        pass
    if brief_path is not None:
        try:
            from agentflow_loop import brief
            lines.extend(e for e in brief._lines(brief_path) if "autopilot:" in e)
        except Exception:                                                # noqa: BLE001
            pass
    dated = sorted(((t, l) for t, l in
                    ((_line_ts(l), l) for l in lines)
                    if t is None or bound is None or t >= bound),
                   key=lambda pair: (pair[0] is None, pair[0] or datetime.max))
    return "\n".join(l for _t, l in dated) or "no autopilot-gated actions recorded"
