"""The merged-tree verify-result cache: a suite another install already ran
green is not re-run (Verify_Result_Cache_Directive).

Evidence records are keyed by (repo, head): the answer "did THIS commit pass"
- but a moved main gives the same merged tree a new head, and the expensive
question is really "did this exact merged tree pass this exact command". This
cache keys that: (merged_tree, suite_cmd + tier, env_hash), one JSON file per
key under <state_dir>/verify-cache/, written atomically like evidence.write.

Only a real pass is ever stored or reused: record() and ingest() gate on the
run's own `safe`/pass outcome, counts must show passed>0 and nothing failed
or skipped, and a stored `floor` (the most tests ever seen collected for the
key) keeps a partial-collect run from ever reading as green. Every other
doubt is a miss too: a conflicted merge has no tree so no key; an empty or
unknown `by` (or one claiming this install's name without the `local` marker
record() alone writes), an unreadable file, an expired record or a key that
does not match the stored one is a miss. The cache can only ever save work -
it never changes a verdict, and the integrity check still runs fresh on a
hit.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

DIR_NAME = "verify-cache"
INGEST_STATE = "ingest-state.json"
SHORT = 16                    # the key digest's filename form; the full parts live inside
DEFAULT_MAX_AGE_HOURS = 72
_ENV_FILES = ("uv.lock", "pyproject.toml", ".python-version")
_N_FLAG_RE = re.compile(r"(?:^|\s)(?:-n\s+\d+|--shards\s+\d+"
                        r"|-p\s+directive_queue_mcp\.testing_shard"
                        r"|--shard-durations\s+\S+)(?=\s|$)")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _cfg(settings) -> dict:
    """[verify.cache], read permissively: enabled (true), max_age_hours (72),
    trust_peers (false - the ledger carries no authentication, so a peer's
    verdict is reused only when this install explicitly opts in)."""
    raw = ((getattr(settings, "verify", None) or {}).get("cache") or {}) \
        if settings is not None else {}
    return {
        "enabled": bool(raw.get("enabled", True)),
        "max_age_hours": float(raw.get("max_age_hours", DEFAULT_MAX_AGE_HOURS)
                               or DEFAULT_MAX_AGE_HOURS),
        "trust_peers": bool(raw.get("trust_peers", False)),
    }


def strip_workers(suite_cmd: str) -> str:
    """The `-n N` xdist flag and the shard flags, removed: worker or shard
    count never changes a verdict - the shards partition the same tests."""
    return _N_FLAG_RE.sub(" ", str(suite_cmd or "")).strip()


def env_hash(git, repo_root, merged_tree: str, *,
             platform_name: str | None = None) -> str:
    """sha256 over `sys.platform`, the running interpreter's version, and the
    merged tree's uv.lock + pyproject.toml + .python-version (`git show
    <tree>:<file>`; a missing file hashes as empty). Any OS, dependency or
    interpreter change is a different key."""
    h = hashlib.sha256()
    h.update(str(platform_name or sys.platform).encode())
    h.update(b"\0")
    h.update(platform.python_version().encode())
    for name in _ENV_FILES:
        h.update(name.encode())
        h.update(b"\0")
        code, out = git(repo_root, "show", f"{merged_tree}:{name}")
        h.update((out if code == 0 else "").encode())
        h.update(b"\0")
    return h.hexdigest()


def key_for(merged_tree: str, suite_cmd: str, tier: str, env: str) -> str:
    """The cache key's full hex digest; "" when there is no merged tree (a
    conflicted merge - no key, always run). `suite_cmd` arrives already
    worker-stripped (or the recipe's joined step commands)."""
    if not merged_tree:
        return ""
    h = hashlib.sha256()
    for part in (merged_tree, strip_workers(suite_cmd), str(tier or "full"), env):
        h.update(str(part).encode())
        h.update(b"\0")
    return h.hexdigest()


def dir_for(state_dir) -> Path:
    return Path(state_dir) / DIR_NAME


def path_for(state_dir, key: str) -> Path:
    return dir_for(state_dir) / f"{key[:SHORT]}.json"


def _age_s(at: str, now: datetime | None = None) -> float:
    try:
        then = datetime.fromisoformat(str(at))
    except ValueError:
        return float("inf")
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return max(0.0, ((now or datetime.now(timezone.utc)) - then).total_seconds())


def _own_name(settings) -> str:
    name = str(getattr(settings, "name", "") or "")
    if name:
        return name
    try:
        from agentflow_loop import evidence
        return evidence.default_by()
    except Exception:                                                    # noqa: BLE001
        return ""


def _peer_names(settings) -> set:
    """Known install names besides this one: [collective] peers (peers._specs)."""
    names = set()
    if settings is None:
        return names
    try:
        from agentflow_loop import peers
        for spec in peers._specs(settings):
            names.add(peers._install(spec))
    except Exception:                                                    # noqa: BLE001
        pass
    names.discard("?")
    return names


def is_local(rec: dict, settings) -> bool:
    """A record this install ran itself: `by` its own name AND the `local`
    marker only record() writes (ingest() never sets it)."""
    by = str(rec.get("by") or "").strip()
    return bool(by) and by == _own_name(settings) and rec.get("local") is True


def trusted(rec: dict, settings) -> bool:
    """A record is reused only when it was produced locally (`by` this
    install AND the `local` marker only record() writes — the ledger's
    `install` field is self-declared on an unauthenticated channel, so a
    forged record claiming this install's own name counts as a peer), or
    (with trust_peers) when `by` names a peer the list knows. An empty or
    unknown `by` is never trusted."""
    by = str(rec.get("by") or "").strip()
    if not by:
        return False
    if by == _own_name(settings):
        return is_local(rec, settings)
    cfg = _cfg(settings)
    return cfg["trust_peers"] and by in _peer_names(settings)


def _read(state_dir, key: str) -> dict | None:
    try:
        data = json.loads(path_for(state_dir, key).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def lookup(state_dir, key: str, *, settings=None, now: datetime | None = None) -> dict | None:
    """The cached record for `key` when it is reusable - a recorded pass with
    tests to its name, unexpired, from a trusted `by`, filed under this exact
    key - else None. A missing/malformed file is a miss, never an error
    (evidence.read's posture)."""
    if not state_dir or not key:
        return None
    cfg = _cfg(settings)
    if not cfg["enabled"]:
        return None
    rec = _read(state_dir, key)
    if rec is None:
        return None
    if rec.get("key") != key:
        return None                    # the 16-char filename is not proof of the key
    if rec.get("safe") is not True or rec.get("outcome") != "pass":
        return None                    # only a recorded pass is ever reusable
    try:
        if int(rec.get("failed", 0)) > 0 or int(rec.get("skipped", 0)) > 0 \
                or int(rec.get("passed", 0)) <= 0:
            return None                # losses, skips or a test-free "pass" are not green
        if int(rec.get("collected", 0)) < int(rec.get("floor", 0)):
            return None                # a partial collect never reads as a full pass
    except (TypeError, ValueError):
        return None
    if _age_s(str(rec.get("at") or ""), now) > cfg["max_age_hours"] * 3600:
        return None
    if not trusted(rec, settings):
        return None
    return rec


def _write_file(state_dir, key: str, record: dict) -> Path:
    path = path_for(state_dir, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n",
                   encoding="utf-8")
    tmp.replace(path)
    return path


def record(state_dir, rep, repo: str, *, tier: str = "full", settings=None,
           by: str | None = None):
    """The cache file for a PASSED verify run's Report. "" otherwise: only a
    `safe` verdict with real passing counts is stored - a hit can only ever
    be green, so there is nothing to file for a failing, skipped or test-free
    run."""
    merged = str(getattr(rep, "merged_tree", "") or "")
    sd = Path(state_dir) if state_dir else None
    if sd is None:
        try:
            from agentflow_loop import evidence
            sd = evidence.default_state_dir()
        except Exception:                                                # noqa: BLE001
            sd = None
    if not merged or sd is None or not _cfg(settings)["enabled"] \
            or getattr(rep, "safe", False) is not True:
        return ""
    env = str(getattr(rep, "env_hash", "") or "")
    cmd = str(getattr(rep, "cache_cmd", "") or getattr(rep, "suite_cmd", "") or "")
    key = key_for(merged, cmd, tier, env)
    if not key:
        return ""
    c = dict(getattr(rep, "counts", {}) or {})
    passed = _int(c.get("passed"))
    failed = _int(c.get("failed")) + _int(c.get("error"))
    skipped = _int(c.get("skipped"))
    collected = passed + failed + skipped
    if passed <= 0 or failed > 0 or skipped > 0:
        return ""                     # a "pass" with no tests or losses is not a green
    if by is None:
        by = _own_name(settings)
    try:
        from agentflow_loop import evidence
        evidence_ref = evidence.ref(repo, str(getattr(rep, "head", "") or ""))
    except Exception:                                                    # noqa: BLE001
        evidence_ref = ""
    prev = _read(sd, key)
    floor = max(collected, _int((prev or {}).get("floor")))
    if collected < floor:
        return ""                     # a partial collect never evicts a fuller record
    rec = {"key": key, "repo": str(repo),
           "merged_tree": merged, "suite_cmd": cmd, "tier": str(tier or "full"),
           "env_hash": env,
           "safe": True, "outcome": "pass",
           "passed": passed, "failed": failed, "skipped": skipped,
           "collected": collected, "floor": floor,
           "seconds": getattr(rep, "suite_seconds", None),
           "at": _now(), "by": str(by or ""), "local": True,
           "head": str(getattr(rep, "head", "") or ""),
           "base": str(getattr(rep, "base_sha", "") or ""),
           "evidence_ref": evidence_ref}
    try:
        return str(_write_file(sd, key, rec))
    except OSError:
        return ""


def _clamp_at(at) -> str:
    """An ingested `at`, clamped to now: a future stamp is a longer expiry."""
    now = datetime.now(timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(at))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return str(at) if parsed <= now else now.isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return now.isoformat(timespec="seconds")


def ingest(state_dir, record: dict, *, settings=None) -> str:
    """A peer's ledger `result` record -> a cache file marked `by=<install>`,
    but only when the record is itself a pass: `safe` true, `outcome` the
    lane's pass verdict, real passing counts. `at` is clamped to now (a forged
    future stamp must not extend expiry) and the key is recomputed from the
    record's own components - a claimed key is never trusted. "" otherwise.
    Trust is still a lookup-time gate: an unknown `by` may be stored but is
    never reused."""
    try:
        merged = str(record.get("merged_tree") or "")
        cmd = str(record.get("suite_cmd") or "")
        env = str(record.get("env_hash") or "")
        tier = str(record.get("tier") or "full")
        repo = str(record.get("repo") or "")
        by = str(record.get("install") or record.get("by") or "")
        counts = dict(record.get("counts") or {})
    except (TypeError, AttributeError):
        return ""
    sd = Path(state_dir) if state_dir else None
    if sd is None or not merged or not cmd:
        return ""
    if record.get("safe") is not True or str(record.get("outcome")) != "safe":
        return ""                     # not a pass verdict: nothing here to reuse
    if record.get("reuse_kind") == "docs-only":
        return ""                     # derived from a base GREEN: never re-seeded
    key = key_for(merged, cmd, tier, env)
    if not key:
        return ""
    passed = _int(counts.get("passed"))
    failed = _int(counts.get("failed")) + _int(counts.get("error"))
    skipped = _int(counts.get("skipped"))
    collected = passed + failed + skipped
    if passed <= 0 or failed > 0 or skipped > 0:
        return ""
    prev = _read(sd, key)
    floor = max(collected, _int((prev or {}).get("floor")))
    if collected < floor:
        return ""
    try:
        from agentflow_loop import evidence
        evidence_ref = evidence.ref(repo, str(record.get("sha") or ""))
    except Exception:                                                    # noqa: BLE001
        evidence_ref = ""
    try:
        rec = {"key": key, "repo": repo, "merged_tree": merged, "suite_cmd": cmd,
               "tier": tier, "env_hash": env,
               "safe": True, "outcome": "pass",
               "passed": passed, "failed": failed, "skipped": skipped,
               "collected": collected, "floor": floor,
               "seconds": record.get("duration_s"),
               "at": _clamp_at(record.get("at")), "by": by,
               "head": str(record.get("sha") or ""),
               "base": str(record.get("base") or ""),
               "evidence_ref": evidence_ref}
        return str(_write_file(sd, key, rec))
    except (OSError, TypeError, ValueError):
        return ""


def ingest_records(state_dir, records, *, settings=None) -> int:
    """Every ledger `result` record in `records`, ingested; the count written.
    Never raises - a dead or partial record costs nothing."""
    n = 0
    for rec in records or []:
        try:
            if isinstance(rec, dict) and rec.get("type") == "result" \
                    and ingest(state_dir, rec, settings=settings):
                n += 1
        except Exception:                                                # noqa: BLE001
            pass
    return n


def result_fields(rep) -> dict:
    """The cache key fields a verify-lane `result` record carries so a peer
    ingesting it can reuse the verdict (kept here so verify_lane stays small)."""
    reuse = getattr(rep, "reuse", None) or {}
    return {"merged_tree": str(getattr(rep, "merged_tree", "") or ""),
            "suite_cmd": str(getattr(rep, "cache_cmd", "")
                             or getattr(rep, "suite_cmd", "") or ""),
            "env_hash": str(getattr(rep, "env_hash", "") or ""),
            # additive audit fields (verify_reuse); absent on a real run
            **({"reuse_kind": reuse.get("kind"), "reuse_reason": reuse.get("reason")}
               if reuse else {})}


def ingest_ledger(settings, records):
    """The lane's ledger read, ingested only past its last-seen length (the
    waterline lives in <state_dir>/verify-cache/ingest-state.json; a rotated -
    shorter - ledger restarts the scan from the top). Returns `records`
    unchanged so it can wrap `ledger.read()` inline. Never raises."""
    try:
        sd = getattr(settings, "state_dir", None)
        if sd is None:
            return records
        records = records or []
        try:
            state = json.loads(
                (dir_for(sd) / INGEST_STATE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        seen = _int(state.get("seen"))
        if seen > len(records):
            seen = 0                       # the ledger rotated: rescan the tail
        if len(records) > seen:
            ingest_records(sd, records[seen:], settings=settings)
            try:                         # mark after ingesting: a crash rescans, never skips
                path = dir_for(sd) / INGEST_STATE
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"seen": len(records)}), encoding="utf-8")
                os.replace(tmp, path)
            except OSError:
                pass
    except Exception:                                                    # noqa: BLE001
        pass
    return records
