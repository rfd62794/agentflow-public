"""The read-only per-kind janitor readiness report.

Every built kind is previewed once, one kind per ``janitor_pass`` call, with
``dry_run=True`` and the caller's preview budget handed through.  The report
itself writes only ``<state_dir>/janitor/readiness.json`` and
``readiness.md``; a preview is still a preview, so the pass writes no ledger,
cursor, cache, quarantine or kind report.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import janitor
from agentflow_loop.janitor_kind_meta import META

TAIL_BYTES = 1_000_000
DONE_STATUSES = {"Done"}


# --- settings and queue-status reads -------------------------------------------


def _with_janitor(settings, cfg: dict):
    """`settings` with its janitor mapping swapped for `cfg`, properties kept.

    A real Settings is a frozen dataclass whose path properties
    (``dispatch_logs``, ``inbox``...) are not fields, so a field-only copy
    would drop them and a kind that reads one would fail its preview.
    ``dataclasses.replace`` keeps the class, and with it every property.
    """
    if dataclasses.is_dataclass(settings) and not isinstance(settings, type):
        return dataclasses.replace(settings, janitor=cfg)
    clone = copy.copy(settings)
    try:
        setattr(clone, "janitor", cfg)
        return clone
    except (AttributeError, TypeError):
        attrs = {name: getattr(settings, name) for name in dir(settings)
                 if not name.startswith("_")}
        attrs["janitor"] = cfg
        return SimpleNamespace(**attrs)


def _preview_settings(settings, kind: str):
    """Settings for one safe preview, plus the note the report must carry.

    The copy is the important part: readiness never edits the install's real
    janitor mapping.  main_red's queue-filing key and devin_store's act mode
    are forced back to their report-only forms for the preview.
    """
    raw = getattr(settings, "janitor", None) or {}
    cfg = copy.deepcopy(raw) if isinstance(raw, dict) else {}
    note = None
    if kind == "main_red":
        sec = cfg.get("main_red")
        sec = dict(sec) if isinstance(sec, dict) else {}
        if sec.get("apply"):
            note = "preview forced through the report-only path: [janitor.main_red] apply treated as false"
        sec["apply"] = False
        cfg["main_red"] = sec
    elif kind == "devin_store":
        sec = cfg.get("devin_store")
        was_act = False
        if isinstance(sec, str):
            was_act = sec.strip().lower() == "act"
            sec = {}
        else:
            sec = dict(sec) if isinstance(sec, dict) else {}
            was_act = str(sec.get("mode") or "").strip().lower() == "act"
        if was_act:
            note = "preview forced through the report-only path: [janitor.devin_store] mode treated as report"
        sec["mode"] = "report"
        cfg["devin_store"] = sec
    return _with_janitor(settings, cfg), note


def _directive_paths(workspace: Path, filename: str):
    """Possible queue files named `filename`, without hard-coding a repo name."""
    direct = workspace / "docs" / "directives" / filename
    yield direct
    try:
        children = sorted((p for p in workspace.iterdir() if p.is_dir()),
                          key=lambda p: p.name.lower())
    except OSError:
        return
    for child in children:
        yield child / "docs" / "directives" / filename


def _directive_status(settings, filename: str) -> str | None:
    """The queue status read from the repo text only; nothing is run."""
    try:
        workspace = Path(settings.workspace)
    except (TypeError, AttributeError):
        return None
    try:
        from directive_queue_mcp import queue_block as qb
    except Exception:                                                # noqa: BLE001
        return None
    for path in _directive_paths(workspace, filename):
        try:
            if not path.is_file():
                continue
            state = qb.parse(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if state is not None:
            return state.status
    return None


def _unmet_needs(settings, filenames, cache: dict) -> list[str]:
    unmet = []
    for filename in filenames or ():
        if filename not in cache:
            cache[filename] = _directive_status(settings, filename)
        if cache[filename] not in DONE_STATUSES:
            unmet.append(filename)
    return unmet


# --- last real pass --------------------------------------------------------------


def _tail_lines(path: Path, max_bytes: int = TAIL_BYTES) -> list[str]:
    """The tail of a jsonl file, bounded so a huge ledger is never scanned whole."""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(-max_bytes, os.SEEK_END)
            data = handle.read().decode("utf-8", errors="replace")
    except (OSError, TypeError, ValueError):
        return []
    lines = data.splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]                    # first line may be partial
    return lines


def _last_real_pass(settings) -> dict | None:
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return None
    for line in reversed(_tail_lines(Path(state_dir) / "janitor.jsonl")):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("kind") == "pass" and not row.get("dry_run"):
            return row
    return None


def _error_texts(row: dict) -> list[str] | None:
    """The pass record's kind-prefixed error texts; None for a record without them."""
    texts = row.get("error_texts")
    if isinstance(texts, str):
        texts = [texts]
    return [str(text) for text in texts] if isinstance(texts, list) else None


def _enabled_verdict(settings, kind: str) -> str:
    """Healthy or degraded from THIS kind's errors in the last real pass.

    Error texts are ``"<kind>: ..."``, so another kind's error never degrades
    this one.  When the record lacks texts, or the texts were cut at ten and
    none is this kind's, the kind's share is unknown and the whole-pass count
    decides - degraded, never a guessed healthy.
    """
    row = _last_real_pass(settings)
    if row is None:
        return "enabled degraded: no real pass recorded"
    try:
        total = int(row.get("errors") or 0)
    except (TypeError, ValueError):
        total = 0
    texts = _error_texts(row)
    if texts is not None:
        own = [text for text in texts if text.startswith(f"{kind}:")]
        if own:
            extra = f" (+{len(own) - 1} more)" if len(own) > 1 else ""
            return f"enabled degraded: {own[0]}{extra}"
        if total <= len(texts):
            return "enabled healthy"
    if total == 0:
        return "enabled healthy"
    if texts is None:
        return (f"enabled degraded: {total} error(s) in the last real pass; "
                "the record has no error texts to attribute them")
    return (f"enabled degraded: {total} error(s) in the last real pass; only "
            f"{len(texts)} recorded and none is {kind}'s, so its share is unknown")


# --- preview measurement ---------------------------------------------------------


def _run_preview(settings, now, seams, kind: str, budget_s: float) -> tuple[dict, float]:
    """One kind's preview, measured; an exception becomes this kind's error row."""
    started = time.monotonic()
    try:
        out = janitor.janitor_pass(settings, now, dry_run=True, kinds={kind},
                                   seams=seams, budget_s=budget_s)
    except Exception as exc:                                             # noqa: BLE001
        out = {"reaped": [], "reported": [], "skipped": [], "purged": [],
               "errors": [f"{kind}: readiness preview failed: {exc}"],
               "deferred": []}
    return out, round(time.monotonic() - started, 1)


_REAPED_ROW = re.compile(r"^(?P<kind>[A-Za-z_][\w-]*): (?P<rest>.+)$", re.DOTALL)
#: What follows the path's `` -> `` in a reaped row: an action phrase
#: (git_locks, publish_temp, the done/review worktree kinds) or the
#: absolute destination (janitor_quarantine, janitor_caches, janitor_ledgers).
_ACTION_HEAD = re.compile(r"^(?:would (?:reap|remove|delete)|reaped|removed|deleted)\b"
                          r"|^(?:/|[A-Za-z]:[\\/]|\\\\)")
#: ``out["candidates"]`` classes (done_worktrees/review_worktrees _classify,
#: borrowed by disk_pressure): only "reapable" is acted on.  "keep" (a
#: protected repo, a live row, a max_per_pass cap rewrite) and "reported"
#: (a junction, outside the root) never are.  A row with no class is a
#: producer that lists only what it would act on.
_REAPABLE_CLASSES = {"reapable"}


def _split_reaped(rest: str) -> tuple[str, str] | None:
    """(path, tail) at the LAST `` -> `` whose tail starts with an action or
    destination, so a `` -> `` inside the path or the proof cannot cut it;
    the first `` -> `` when none does; None when the row has none."""
    cuts = [m.start() for m in re.finditer(re.escape(" -> "), rest)]
    if not cuts:
        return None
    chosen = next((cut for cut in reversed(cuts)
                   if _ACTION_HEAD.match(rest[cut + 4:])), cuts[0])
    return rest[:chosen], rest[chosen + 4:]


def _reaped_rows(out: dict) -> list[dict]:
    """Would-reap paths parsed from ``reaped`` rows.

    Every path-acting producer writes ``"<kind>: <path> -> <dest-or-action>
    (<proof>)"`` (janitor_quarantine._reap, git_locks, janitor_publish_temp,
    janitor_caches, janitor_ledgers, the done/review worktree kinds).  Rows
    with no `` -> `` (ghostbuster's ``"<kind>: <label> - marked dead"``) name
    no path.  Only an absolute path is kept: a relative label resolved
    against the cwd would be noise, never evidence.
    """
    rows = []
    for text in list(out.get("reaped") or []):
        match = _REAPED_ROW.match(str(text))
        split = _split_reaped(match.group("rest")) if match else None
        if split is None:
            continue
        path, tail = split[0].strip(), split[1]
        if not path or not Path(path).is_absolute():
            continue
        proof = re.search(r"\(([^()]*)\)\s*$", tail)
        rows.append({"path": path, "bytes": None,
                     "reason": proof.group(1) if proof else tail.strip()})
    return rows


def _all_candidates(out: dict) -> list[dict]:
    """Every would-reap path: reapable (or classless) ``candidates`` rows, then
    parsed ``reaped`` rows.  Kept and reported rows are not would-reap rows,
    so they neither block a kind nor show as top candidates."""
    rows, seen = [], set()
    for cand in list(out.get("candidates") or []) + _reaped_rows(out):
        if not isinstance(cand, dict):
            continue
        cls = cand.get("class")
        if cls is not None and str(cls) not in _REAPABLE_CLASSES:
            continue
        try:
            size = int(cand["bytes"]) if cand.get("bytes") is not None else None
        except (TypeError, ValueError):
            size = None
        reason = cand.get("reason") or cand.get("class") or cand.get("row") or ""
        path = str(cand.get("path") or "")
        if path and path in seen:
            continue
        seen.add(path)
        rows.append({"path": path, "bytes": size, "reason": str(reason)})
    return rows


def _candidates(out: dict) -> list[dict]:
    """The report's top five: ``path, bytes, reason``."""
    return _all_candidates(out)[:5]


def _budget_no_rows(kind: str, out: dict) -> str | None:
    """The deferral text when the budget stopped the preview before row one."""
    for text in list(out.get("deferred") or []):
        text = str(text)
        if not (text == kind or text.startswith(f"{kind}:")):
            continue
        if "pass budget spent" in text:
            return text
        match = re.search(r"at row\s+(\d+)\s*(?:of|/)", text)
        if match and int(match.group(1)) == 0:
            return text
        if "preview budget spent" in text and match is None:
            return text
    return None


# --- protected/user-data candidate gate ------------------------------------------


def _canon(path) -> str:
    try:
        text = str(Path(path).resolve())
    except (OSError, RuntimeError, TypeError, ValueError):
        text = str(path)
    return os.path.normcase(os.path.normpath(text))


def _same_or_within(path, root) -> bool:
    child, parent = _canon(path), _canon(root)
    return child == parent or child.startswith(parent + os.sep)


def _parts(path) -> list[str]:
    return [part.lower() for part in re.split(r"[/\\]+", str(path)) if part]


def _never_paths(settings, seams) -> tuple[list[Path], str | None]:
    """(the scratch gate's NEVER list, None), or ([], why) when it cannot be read.

    Fail closed: a lookup that raises (the repos seam absent, raising or
    empty) is never replaced by a shorter list - the caller blocks instead.
    """
    try:
        from agentflow_loop import janitor_scratch_gate
        return [Path(p) for p in janitor_scratch_gate.never_paths(settings, seams)], None
    except Exception as exc:                                         # noqa: BLE001
        return [], f"NEVER list unavailable ({type(exc).__name__}: {exc})"


def _candidate_guard_hit(settings, seams, candidates: list[dict]) -> str | None:
    """Why a candidate must keep the kind blocked, or None.

    The NEVER roots are dangerous targets themselves: exact equality,
    or a candidate broad enough to contain one, blocks.  A protected repo is
    stricter - anything inside it or named for it in the worktrees root blocks.
    """
    if not any(str(cand.get("path") or "") for cand in candidates):
        return None
    never, why = _never_paths(settings, seams)
    if why is not None:
        return f"{why}; {len(candidates)} would-reap path(s) unchecked"
    protected = [(str(p), str(p).lower())
                 for p in getattr(settings, "protected", ()) or ()]
    try:
        workspace = Path(settings.workspace)
    except (TypeError, AttributeError):
        workspace = Path(".")
    for cand in candidates:
        path_text = str(cand.get("path") or "")
        if not path_text:
            continue
        path = Path(path_text)
        for root in never:
            if _canon(root) == _canon(workspace):
                hit = _same_or_within(root, path)      # children of the workspace are excepted
            else:
                hit = (_same_or_within(path, root)
                       or _same_or_within(root, path))
            if hit:
                return f"candidate {path_text} lands on user-data path {root}"
        for display, repo in protected:
            if not repo:
                continue
            root = workspace / repo
            if _same_or_within(path, root):
                return f"candidate {path_text} is under protected repo {display}"
            for part in _parts(path_text):
                if part == repo or part.startswith(f"{repo}--"):
                    return f"candidate {path_text} belongs to protected repo {display}"
    return None


# --- rows, verdicts and report text ----------------------------------------------


def _flip(row: dict) -> dict:
    kind = row["kind"]
    note = ""
    if row.get("apply_key"):
        note = f"keep [janitor.{kind}] {row['apply_key']} = false for the wave-1 flip"
    if int(row.get("wave") or 0) == 4:
        note = "wave 4: only after Robert's logged decision"
    return {"kind": kind, "key": f"[janitor.kinds] {kind} = true",
            "reversal": f"set [janitor.kinds] {kind} = false (or delete the key)",
            "note": note}


def _row_for(kind: str, enabled: bool, out: dict, seconds: float,
             preview_note: str | None) -> dict:
    meta = dict(META[kind])
    errors = [str(e) for e in list(out.get("errors") or [])]
    deferred = [str(d) for d in list(out.get("deferred") or [])]
    return {"kind": kind, **meta, "enabled": bool(enabled),
            "seconds": round(float(seconds), 1),
            "would_reap": len(list(out.get("reaped") or [])),
            "reported": len(list(out.get("reported") or [])),
            "skipped": len(list(out.get("skipped") or [])),
            "errors": len(errors), "first_error": errors[0] if errors else "",
            "error_texts": errors[:10], "deferred": deferred,
            "candidates": _candidates(out),
            "preview_note": preview_note or "", "verdict": ""}


def _verdict(settings, seams, row: dict, out: dict, unmet: list[str]) -> str:
    kind = row["kind"]
    if row["enabled"]:
        return _enabled_verdict(settings, kind)
    if unmet:
        return "ready after " + ", ".join(unmet)
    if row["errors"]:
        return f"blocked: {row['first_error']}"
    budget = _budget_no_rows(kind, out)
    if budget is not None:
        return f"blocked: {budget}"
    guard = _candidate_guard_hit(settings, seams, _all_candidates(out))
    if guard is not None:
        return f"blocked: {guard}"
    return "ready"


def _unbuilt_row(kind: str) -> dict:
    meta = dict(META[kind])
    return {"kind": kind, **meta, "enabled": False, "seconds": 0.0,
            "would_reap": 0, "reported": 0, "skipped": 0, "errors": 0,
            "first_error": "", "error_texts": [], "deferred": [],
            "candidates": [], "preview_note": "", "verdict": "not built"}


def _sort_rows(rows: list[dict]) -> list[dict]:
    order = {kind: idx for idx, kind in enumerate(tuple(janitor.KINDS) + tuple(janitor.NOT_YET_BUILT))}
    return sorted(rows, key=lambda row: (int(row.get("wave") or 0) or 99,
                                         order.get(row["kind"], 999)))


def _cell(value) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def table_text(report: dict) -> str:
    """The CLI table: kind, wave, enabled, verdict, would-reap, seconds."""
    lines = ["| kind | wave | enabled | verdict | would-reap | seconds |",
             "|---|---:|---|---|---:|---:|"]
    for row in _sort_rows(report.get("kinds") or []):
        wave = row.get("wave") or "-"
        lines.append(f"| {_cell(row['kind'])} | {wave} | {str(row['enabled']).lower()} "
                     f"| {_cell(row['verdict'])} | {row['would_reap']} "
                     f"| {row['seconds']:.1f} |")
    return "\n".join(lines)


def render_markdown(report: dict) -> str:
    lines = ["# Janitor readiness", "",
             f"generated: {report.get('generated_at')}",
             f"preview budget: {report.get('budget_s'):g}s per kind, one kind per preview", "",
             table_text(report), "", "## Enable order", ""]
    ready = report.get("ready_order") or []
    if not ready:
        lines.append("No kind is currently `ready`.")
    flips = {flip["kind"]: flip for flip in report.get("recommended") or []}
    for idx, kind in enumerate(ready, 1):
        flip = flips.get(kind) or _flip(next(r for r in report["kinds"] if r["kind"] == kind))
        note = f" — {flip['note']}" if flip.get("note") else ""
        lines.append(f"{idx}. `{flip['key']}`; reversal: {flip['reversal']}{note}")
    notes = [row for row in report.get("kinds") or [] if row.get("preview_note")]
    if notes:
        lines += ["", "## Preview safety notes", ""]
        lines += [f"- `{row['kind']}`: {row['preview_note']}" for row in notes]
    candidates = [row for row in report.get("kinds") or [] if row.get("candidates")]
    if candidates:
        lines += ["", "## Top candidates", ""]
        for row in candidates:
            lines.append(f"### `{row['kind']}`")
            for cand in row["candidates"]:
                size = "-" if cand.get("bytes") is None else str(cand["bytes"])
                lines.append(f"- `{cand['path']}` — {size} bytes — {cand['reason']}")
            lines.append("")
    unbuilt = [row for row in report.get("kinds") or [] if not row.get("built")]
    if unbuilt:
        lines += ["", "## Not built", ""]
        lines += [f"- `{row['kind']}`: {row['why']}" for row in unbuilt]
    return "\n".join(lines).rstrip() + "\n"


def build(settings, now, seams, budget_s) -> dict:
    """Build and write the readiness report; read-only apart from its two files."""
    seams = seams if seams is not None else janitor.default_seams(settings)
    cfg = janitor._cfg(settings)
    statuses: dict[str, str | None] = {}
    rows = []
    for kind in janitor.KINDS:
        meta = META[kind]
        preview_settings, note = _preview_settings(settings, kind)
        out, seconds = _run_preview(preview_settings, now, seams, kind, budget_s)
        row = _row_for(kind, cfg["kinds"].get(kind, False), out, seconds, note)
        unmet = _unmet_needs(settings, meta.get("needs_merged") or (), statuses)
        row["verdict"] = _verdict(settings, seams, row, out, unmet)
        rows.append(row)
    rows.extend(_unbuilt_row(kind) for kind in janitor.NOT_YET_BUILT)

    registry_order = {kind: idx for idx, kind in enumerate(janitor.KINDS)}
    ready = sorted((row for row in rows if row["verdict"] == "ready"),
                   key=lambda row: (int(row.get("wave") or 99),
                                    registry_order.get(row["kind"], 999)))
    ready_names = [row["kind"] for row in ready]
    recommended = [_flip(row) for row in ready]
    state_root = Path(settings.state_dir) / "janitor"
    json_path = state_root / "readiness.json"
    md_path = state_root / "readiness.md"
    generated = now.isoformat(timespec="seconds") if isinstance(now, datetime) else str(now)
    report = {"generated_at": generated, "budget_s": float(budget_s),
              "kinds": rows, "ready_order": ready_names,
              "recommended": recommended,
              "report_json": str(json_path), "report_md": str(md_path)}
    state_root.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n",
                         encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return report


def cli(settings, *, apply: bool = False, budget_s=None, json_out: bool = False,
        kind=None, dry_run: bool = False, full: bool = False,
        report: bool = False) -> int:
    """The `agentflow janitor --readiness` dispatch body; refusals come first."""
    if apply:
        print("janitor --readiness is read-only and refuses --apply", file=sys.stderr)
        return 2
    refused = [flag for flag, on in (("--kind", kind), ("--dry-run", dry_run),
                                     ("--full", full), ("--report", report)) if on]
    if refused:
        print(f"janitor --readiness refuses {', '.join(refused)}: it always previews "
              "every kind, one kind per bounded preview, is already a dry run, "
              "and is its own report", file=sys.stderr)
        return 2
    raw = getattr(settings, "janitor", None) or {}
    get = raw.get if isinstance(raw, dict) else (lambda k, d=None: getattr(raw, k, d))
    budget = budget_s if budget_s is not None else float(get("preview_budget_s", 120) or 120)
    report = build(settings, datetime.now(timezone.utc), None, budget)
    if json_out:
        print(json.dumps(report, default=str))
    else:
        print(table_text(report))
        print(f"readiness.md: {report['report_md']}")
    return 0
