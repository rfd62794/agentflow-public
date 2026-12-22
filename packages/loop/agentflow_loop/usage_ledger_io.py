"""File and git side of the shared usage ledger (agentflow_budget.usage_ledger, spec
docs/USAGE_LEDGER.md).

- `collect` turns this install's existing stores into ledger rows and moments and appends
  the ones that are new or changed to <state_dir>/usage/rows.jsonl and moments.jsonl.
- `record` / `record_moments` append rows or moments any agent hands in (a cloud session,
  a bot reached only by mail, a person pasting a credit reading).
- `publish` commits this install's recent rows and moments as rows.jsonl / moments.jsonl,
  the only files on refs/heads/usage/<install>, with git plumbing (the working tree, index
  and branch are never touched - the collective status ref's approach), and pushes it.
- `load_all` reads the local ledger plus every install's published ref, so a rollup on
  any machine sees all of them.

Never raises into a caller's work: a failed read is an empty list, a failed write returns
counts of 0, the same contract as every other ledger.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agentflow_budget import usage_adapters as ua, usage_ledger as ul

ROWS = "usage/rows"
MOMENTS = "usage/moments"
REF_PREFIX = "refs/heads/usage/"
PUBLISH_DAYS = 35


def _read_jsonl(path: Path) -> list[dict]:
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def rows_path(state_dir) -> Path:
    return Path(state_dir) / "usage" / "rows.jsonl"


def moments_path(state_dir) -> Path:
    return Path(state_dir) / "usage" / "moments.jsonl"


def read_rows(state_dir) -> list[dict]:
    return _read_jsonl(rows_path(state_dir))


def read_moments(state_dir) -> list[dict]:
    return _read_jsonl(moments_path(state_dir))


KEEP_DAYS = 90                       # local history kept; publish shares the last 35
TRIM_SLACK_DAYS = 7                  # trim rewrites once the oldest line is this far past
MAX_BYTES = 20 * 1024 * 1024         # a file past this is compacted at once
#: The ledger registry (ledgers.py) carries these as the usage files' retention_days and
#: max_bytes, marked trimmed_by this module: the janitor never quarantines a file trim()
#: keeps. test_usage_ledger_io pins the two equal.


def _private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def trim(state_dir, now: datetime | None = None, days: int = KEEP_DAYS,
         max_bytes: int = MAX_BYTES) -> dict:
    """Keep both ledger files bounded: when a file is over `max_bytes`, or its oldest line
    is older than `days` plus TRIM_SLACK_DAYS (so this runs about weekly, not on every
    append), rewrite it compacted (one copy per row_id, every point of a cumulative
    series) and without lines older than `days`. The rewrite is atomic and the file
    stays owner-only. Never raises."""
    now = now or datetime.now(timezone.utc)
    out = {}
    for path, squash in ((rows_path(state_dir), ul.compact),
                         (moments_path(state_dir), ul.latest_moments)):
        try:
            if not path.exists():
                continue
            size = path.stat().st_size
            with open(path, encoding="utf-8") as handle:
                first = handle.readline()
            try:
                oldest = ul.parse_ts(json.loads(first).get("ts")) if first.strip() else None
            except (ValueError, AttributeError):
                oldest = None
            stale = oldest is not None and oldest < now - timedelta(days=days + TRIM_SLACK_DAYS)
            if size <= max_bytes and not stale:
                continue
            kept = _recent(squash(_read_jsonl(path)), now, days)
            tmp = path.with_suffix(".jsonl.tmp")
            with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                handle.writelines(json.dumps(i) + "\n" for i in kept)
            _private(tmp)
            os.replace(tmp, path)
            out[path.name] = {"before_bytes": size, "kept": len(kept)}
        except OSError as exc:
            out[path.name] = {"error": str(exc)}
    return out


def _append(state_dir, name: str, records: list[dict], secrets_file=None) -> int:
    from agentflow_loop import ledgers
    n = 0
    for rec in records:
        # The record carries its own v and ts; the registry's envelope keeps them.
        if ledgers.append(state_dir, name, rec, secrets_file=secrets_file) is not None:
            n += 1
    if records:
        _private(Path(state_dir) / (name + ".jsonl"))
        trim(state_dir)
    return n


def _row_sig(row: dict) -> tuple:
    return (row["ts"], row["tokens_in"], row["tokens_out"], row["cache_read"],
            row["cache_write"], row["cost_usd"], row.get("minutes"), row["lane"], row["job"])


def _scrubbed(rec: dict | None, secrets_file) -> dict | None:
    """The record as the ledger will store it: the append path scrubs every record, so
    the dedupe compares scrubbed copies - otherwise an id the scrubber rewrites would
    look new on every collect."""
    if rec is None:
        return None
    try:
        from agentflow_loop import scrub
        out = scrub.scrub_record(rec, secrets_file=secrets_file)
    except Exception:                                                    # noqa: BLE001
        return rec
    for key in ("row_id", "moment_id"):
        if key in rec and out.get(key) != rec[key]:
            out[key] = stable_id(rec[key])
    return out


def stable_id(raw_id: str) -> str:
    """An id the scrubber would redact (a long session id looks like a token) keeps its
    first segment and swaps the rest for a hash, so two sessions never share one
    "[redacted]" id and the raw value never reaches the ledger."""
    head = raw_id.split(":", 1)[0] if ":" in raw_id else "id"
    # "/" not ":" - the scrubber reads "word:long-value" as a credential pair.
    return f"{head}/h{hashlib.sha256(raw_id.encode()).hexdigest()[:20]}"


def record(state_dir, rows, secrets_file=None, install: str = "") -> dict:
    """Append the rows that are new, or whose figures moved since the stored copy of the
    same row_id. `install` fills a row that names none. Returns counts."""
    kept = {r["row_id"]: r for r in ul.latest_by_id(read_rows(state_dir))}
    stored = {k: _row_sig(r) for k, r in kept.items()}
    fresh, bad = [], 0
    for raw in rows or []:
        if isinstance(raw, dict) and install and not raw.get("install"):
            raw = {**raw, "install": install}
        row = _scrubbed(ul.normalize_row(raw), secrets_file)
        if row is None:
            bad += 1
            continue
        if stored.get(row["row_id"]) == _row_sig(row) or _shrunk(kept.get(row["row_id"]), row):
            continue
        stored[row["row_id"]] = _row_sig(row)
        kept[row["row_id"]] = row
        fresh.append(row)
    appended = _append(state_dir, ROWS, fresh, secrets_file)
    return {"appended": appended, "refused": bad, "failed": len(fresh) - appended,
            "unchanged": len(rows or []) - len(fresh) - bad}


def _size(row: dict) -> float:
    return (row["tokens_in"] + row["tokens_out"] + row["cache_read"] + row["cache_write"]
            + (row["cost_usd"] or 0.0) + float(row.get("minutes") or 0.0))


def _shrunk(old: dict | None, new: dict) -> bool:
    """A re-collected delta bucket that is no newer and smaller than the stored copy: its
    source dropped old entries (budget.json keeps only recent days), so it must not
    replace the fuller row."""
    if not old or new["measure"] != "delta" or old["measure"] != "delta":
        return False
    t_old, t_new = ul.parse_ts(old["ts"]), ul.parse_ts(new["ts"])
    return t_old is not None and t_new is not None and t_new <= t_old \
        and _size(new) < _size(old)


def record_moments(state_dir, moments, secrets_file=None, install: str = "") -> dict:
    seen = {m["moment_id"] for m in ul.latest_moments(read_moments(state_dir))}
    fresh, bad = [], 0
    for raw in moments or []:
        if isinstance(raw, dict) and install and not raw.get("install"):
            raw = {**raw, "install": install}
        m = _scrubbed(ul.normalize_moment(raw), secrets_file)
        if m is None:
            bad += 1
            continue
        if m["moment_id"] in seen:
            continue
        seen.add(m["moment_id"])
        fresh.append(m)
    appended = _append(state_dir, MOMENTS, fresh, secrets_file)
    return {"appended": appended, "refused": bad, "failed": len(fresh) - appended,
            "unchanged": len(moments or []) - len(fresh) - bad}


# ---- collect: this install's own stores --------------------------------------------------

def _prices(settings) -> dict:
    try:
        from agentflow_loop import spend_rollup
        return spend_rollup._prices(settings)
    except Exception:                                                    # noqa: BLE001
        return {}


def _genai(settings):
    """The vendored genai-prices table unless `[usage] genai_prices = false` (on by
    default; with false the adapters write exactly what they did before)."""
    try:
        from agentflow_budget import genai_prices
        return genai_prices.table_if_enabled(getattr(settings, "usage", None))
    except Exception:                                                    # noqa: BLE001
        return None


def collect(settings) -> dict:
    """Read budget.json's Claude rows, ledger.jsonl, free/usage.jsonl and the dispatch
    costs.jsonl / runs.jsonl of this install and append what is new. Each source is read
    on its own; one that fails adds nothing and is named in `errors`. A headless run
    recorded in ledger.jsonl with its session id is counted from that line only, not
    again from its transcript."""
    from agentflow_budget import store
    state_dir = Path(settings.state_dir)
    install = str(getattr(settings, "name", "") or "")
    secrets_file = getattr(settings, "secrets_file", None)
    logs = Path(getattr(settings, "dispatch_logs", state_dir / "dispatch_logs"))
    rows, moments, errors = [], [], []

    runs = _read_jsonl(logs / "runs.jsonl")
    costs = _read_jsonl(logs / "costs.jsonl")
    lanes = ua.lanes_from_runs(runs + costs)
    headless = _read_jsonl(Path(getattr(settings, "ledger_file", state_dir / "ledger.jsonl")))
    # A headless `claude -p` run is in ledger.jsonl and also leaves a transcript that
    # budget.json reads: its session's transcript usages are dropped so it counts once.
    dupes = ua.headless_sessions(headless)
    genai = _genai(settings)
    sources = {
        "claude": lambda: ua.from_claude_usages(
            ua.without_sessions(store.load(state_dir / "budget.json").get("usages") or [],
                                dupes),
            install, _prices(settings), lanes, genai=genai),
        "headless": lambda: ua.from_headless_ledger(
            headless, install, _prices(settings) if genai is not None else None,
            genai=genai),
        "free": lambda: ua.from_free_usage(_read_jsonl(state_dir / "free" / "usage.jsonl"),
                                           install, genai=genai),
    }
    counts = {}
    for name, fn in sources.items():
        try:
            got = fn()
        except Exception as exc:                                         # noqa: BLE001
            errors.append(f"{name}: {exc}")
            got = []
        counts[name] = len(got)
        rows.extend(got)
    try:
        d_rows, d_moments = ua.from_dispatch_costs(costs, install)
        rows.extend(d_rows)
        moments.extend(d_moments)
        counts["dispatch"] = len(d_rows)
    except Exception as exc:                                             # noqa: BLE001
        errors.append(f"dispatch: {exc}")
    r = record(state_dir, rows, secrets_file)
    m = record_moments(state_dir, moments, secrets_file)
    if r["failed"] or m["failed"]:
        errors.append(f"write: {r['failed']} rows and {m['failed']} moments not written")
    return {"sources": counts, "rows_appended": r["appended"],
            "moments_appended": m["appended"], "errors": errors}


# ---- publish / load across machines --------------------------------------------------------

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _git(repo, *args, input_text: str | None = None) -> tuple[int, str]:
    kw = {"input": input_text.encode("utf-8")} if input_text is not None \
        else {"stdin": subprocess.DEVNULL}
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                           timeout=120, creationflags=_NO_WINDOW, **kw)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    # Data comes from stdout alone: on Windows git warns on stderr ("LF will be replaced
    # by CRLF") and that warning must never be read as a sha. stderr is kept for errors.
    out = r.stdout if r.returncode == 0 else r.stdout + r.stderr
    return r.returncode, out.decode("utf-8", errors="replace").strip()


def _blob(repo, text: str, git=_git) -> str | None:
    fd, tmp = tempfile.mkstemp(suffix=".jsonl")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        # --no-filters: the blob is the exact bytes, whatever core.autocrlf says.
        code, out = git(repo, "hash-object", "-w", "--no-filters", tmp)
    finally:
        os.unlink(tmp)
    sha = out.strip()
    return sha if code == 0 and _SHA_RE.match(sha) else None


def _recent(items: list[dict], now: datetime, days: int) -> list[dict]:
    cutoff = now - timedelta(days=days)
    return [i for i in items if (ul.parse_ts(i.get("ts")) or cutoff) >= cutoff]


_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_INSTALL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def publish(state_dir, install: str, repo, remote: str | None = "origin",
            now: datetime | None = None, days: int = PUBLISH_DAYS, git=_git) -> dict:
    """Commit the last `days` of this ledger (deduped) on refs/heads/usage/<install>,
    chained on the ref's tip, then push it to `remote` (None: commit only). Only the two
    ledger files are in the tree."""
    if not _INSTALL_RE.match(install or ""):
        return {"ok": False, "error": f"bad install name {install!r}"}
    now = now or datetime.now(timezone.utc)
    rows = _recent(ul.compact(read_rows(state_dir)), now, days)
    moments = _recent(ul.latest_moments(read_moments(state_dir)), now, days)
    blobs = {}
    for name, items in (("rows.jsonl", rows), ("moments.jsonl", moments)):
        text = "".join(json.dumps(i, sort_keys=True) + "\n" for i in items)
        sha = _blob(repo, text, git)
        if sha is None:
            return {"ok": False, "error": f"could not write {name} blob"}
        blobs[name] = sha
    tree_in = "".join(f"100644 blob {sha}\t{name}\n" for name, sha in sorted(blobs.items()))
    code, tree = git(repo, "mktree", input_text=tree_in)
    if code != 0 or not tree.strip():
        return {"ok": False, "error": "mktree failed"}
    ref = REF_PREFIX + install
    if remote:
        git(repo, "fetch", "-q", remote, f"+{ref}:{ref}")    # chain on the published tip
    code, parent = git(repo, "rev-parse", "--verify", "-q", ref)
    if code == 0 and parent.strip():
        code, ptree = git(repo, "rev-parse", f"{parent.strip()}^{{tree}}")
        if code == 0 and ptree.strip() == tree.strip():
            pushed = False
            if remote:
                # A tip that never reached the remote (an earlier push failed) is pushed
                # now rather than waiting for new rows.
                code, out = git(repo, "ls-remote", remote, ref)
                if parent.strip() not in out:
                    code, out = git(repo, "push", "-q", remote, f"{ref}:{ref}")
                    if code != 0:
                        return {"ok": False, "ref": ref, "commit": parent.strip(),
                                "error": f"push failed: {out[-300:]}"}
                    pushed = True
            return {"ok": True, "ref": ref, "commit": parent.strip(), "changed": False,
                    "rows": len(rows), "moments": len(moments), "pushed": pushed}
    args = ["commit-tree", tree.strip(), "-m",
            f"usage {install} {now.isoformat(timespec='seconds')}"]
    if code == 0 and parent.strip():
        args[2:2] = ["-p", parent.strip()]
    code, commit = git(repo, *args)
    if code != 0 or not commit.strip():
        return {"ok": False, "error": "commit-tree failed"}
    code, _ = git(repo, "update-ref", ref, commit.strip())
    if code != 0:
        return {"ok": False, "error": "update-ref failed"}
    pushed = False
    if remote:
        code, out = git(repo, "push", "-q", remote, f"{ref}:{ref}")
        if code != 0:
            return {"ok": False, "ref": ref, "commit": commit.strip(),
                    "error": f"push failed: {out[-300:]}"}
        pushed = True
    return {"ok": True, "ref": ref, "commit": commit.strip(), "changed": True,
            "rows": len(rows), "moments": len(moments), "pushed": pushed}


def published_refs(repo, remote: str | None = "origin", git=_git) -> list[str]:
    """Every install's usage ref, fetched first from `remote` when one is given."""
    if remote:
        git(repo, "fetch", "-q", remote, f"+{REF_PREFIX}*:{REF_PREFIX}*")
    code, out = git(repo, "for-each-ref", "--format=%(refname)", REF_PREFIX)
    return [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []


def _show(repo, ref: str, name: str, git=_git) -> list[dict]:
    code, out = git(repo, "show", f"{ref}:{name}")
    if code != 0:
        return []
    items = []
    for line in out.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            items.append(obj)
    return items


def load_all(state_dir=None, repo=None, remote: str | None = "origin",
             git=_git) -> tuple[list[dict], list[dict]]:
    """(rows, moments): the local ledger plus every published install's, compacted (a
    cumulative row keeps its series of points; rollup() takes the newest)."""
    rows, moments = [], []
    if repo is not None:
        for ref in published_refs(repo, remote, git):
            rows.extend(_show(repo, ref, "rows.jsonl", git))
            moments.extend(_show(repo, ref, "moments.jsonl", git))
    if state_dir is not None:
        rows.extend(read_rows(state_dir))
        moments.extend(read_moments(state_dir))
    return ul.compact(rows), ul.latest_moments(moments)
