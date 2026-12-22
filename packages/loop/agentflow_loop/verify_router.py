"""The verify tier router (Verify_Lane_Width P1): derive a request's tier
BEFORE the RAM fit and heavy admission through the closed classifier
(verify_tier + merge_ready.hold_reason), cached per (repo, base sha, head sha)
in-process and in <state_dir>/verify-router.json. `[verify.router] mode` (or
`[verify.router.repos.<R>] mode`): `shadow` (default) logs `router-shadow:`
and runs exactly the requested tier; `auto` runs what the request's
`tier_mode` earns; `off` does nothing. Every failure is fail-soft (no route =
today's behavior)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agentflow_loop import merge_ready, verify_tier

MODES = ("shadow", "auto", "off")
STATE_FILE = "verify-router.json"
KEEP = 500                                  # newest records kept per table
FAST_TIERS = ("docs", "skip")
_SCOPED = ("targeted", "test-only")
_CACHE: dict = {}


@dataclass(frozen=True)
class Route:
    """`derived`: the diff's tier; `run_tier`: what this install runs/sizes by."""
    requested: str
    derived: str
    run_tier: str
    files: tuple
    held: bool
    runtime_md: bool
    mode: str


def _router_cfg(settings) -> dict:
    raw = getattr(settings, "verify", None)
    cfg = raw.get("router") if isinstance(raw, dict) else None
    return cfg if isinstance(cfg, dict) else {}


def _repo_cfg(settings, repo: str) -> dict:
    repos = _router_cfg(settings).get("repos")
    got = repos.get(str(repo)) if isinstance(repos, dict) else None
    return got if isinstance(got, dict) else {}


def mode_for(settings, repo: str) -> str:
    """`repo`'s own mode, else the global one; unrecognized reads `shadow`."""
    mode = _repo_cfg(settings, repo).get("mode", _router_cfg(settings).get("mode"))
    return mode if mode in MODES else "shadow"


def docs_globs(settings, log=None):
    """`[verify.router] docs_globs`, which may only narrow (narrow_globs)."""
    return verify_tier.narrow_globs(_router_cfg(settings).get("docs_globs"), log)


def targeted_auto(settings, repo: str) -> bool:
    """An auto-derived targeted run counts only for a repo with `targeted =
    "auto"`, `backstop = true` AND a scoped recipe ([verify.recipes.<R>])."""
    cfg = _repo_cfg(settings, repo)
    raw = getattr(settings, "verify", None)
    recipes = raw.get("recipes") if isinstance(raw, dict) else None
    return cfg.get("targeted") == "auto" and cfg.get("backstop") is True \
        and isinstance(recipes, dict) and isinstance(recipes.get(repo), dict)


def tier_mode_of(req: dict, derived: str) -> str | None:
    """How `auto` mode reads a request: its stamped `tier_mode`; a LEGACY
    record (none stamped) with tier `full` is `auto` only when the diff is
    docs-only by the narrowed shape, else `force-full`; any other legacy
    stamp is None (today's floor rule). An unknown stamp is `force-full`."""
    mode = req.get("tier_mode")
    if mode is not None:
        return mode if mode in verify_tier.TIER_MODES else "force-full"
    if str(req.get("tier") or "full") == "full":
        return "auto" if derived in FAST_TIERS else "force-full"
    return None


def auto_tier(settings, repo: str, req: dict, derived: str, declared_tier: str) -> str:
    """The tier `auto` mode runs. `auto`: the derived tier, except a scoped
    pytest tier (targeted/test-only) stays full unless targeted_auto allows
    it (targeted stays as requested); `force-full`: full; else (docs/targeted
    modes, legacy non-full stamps) today's floor rule over `declared_tier`."""
    requested = str(req.get("tier") or "full")
    mode = tier_mode_of(req, derived)
    if mode == "auto":
        if derived in _SCOPED and not targeted_auto(settings, repo):
            return "full"
        return verify_tier.resolve_tier(requested, derived, tier_mode="auto")
    if mode == "force-full":
        return "full"
    return verify_tier.resolve_tier(requested, declared_tier)


def _load(state_dir) -> dict:
    try:
        data = json.loads((Path(state_dir) / STATE_FILE).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save(state_dir, data: dict) -> None:
    path = Path(state_dir) / STATE_FILE
    for table in ("routes", "shadow"):
        items = list((data.get(table) or {}).items())[-KEEP:]
        data[table] = dict(items)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def route(seams, settings, repo_root, req: dict, *, remote: str = "origin",
          state_dir=None, log=None) -> Route | None:
    """The request's Route, or None when the router is off or anything fails
    (the caller then behaves exactly as today). In shadow mode one
    `router-shadow:` line per request id goes to `log`."""
    try:
        repo = str(req.get("repo") or "")
        mode = mode_for(settings, repo)
        git = getattr(seams, "git", None)
        if mode == "off" or git is None or not req.get("sha"):
            return None
        sd = state_dir if state_dir is not None else getattr(settings, "state_dir", None)
        code, out = git(repo_root, "rev-parse", "--verify", "-q",
                        f"{remote}/{req.get('base') or 'main'}")
        base_sha = out.strip().split()[0] if code == 0 and out.strip() else ""
        key = f"{repo}|{base_sha}|{req['sha']}"
        data = _load(sd) if sd else {}
        hit = _CACHE.get(key) or (data.get("routes") or {}).get(key) if base_sha else None
        hit = hit if isinstance(hit, dict) and "numstat" in hit else None
        # (an old cache row has no numstat: derive it fresh)
        if not hit:
            files, numstat = verify_tier.diff_scope(
                git, repo_root, f"{remote}/{req.get('base') or 'main'}",
                str(req["sha"]), remote)
            hit = {"files": list(files), "numstat": numstat}
            if base_sha:
                _CACHE[key] = hit
                data.setdefault("routes", {})[key] = hit
        files = tuple(hit.get("files") or ())
        requested = str(req.get("tier") or "full")
        held = bool(merge_ready.hold_reason(list(files)))
        # Tiers are never cached: the key is the diff, not the request stamp
        # or `docs_globs`. Any merge_ready HOLD path forces full.
        globs = docs_globs(settings, log)
        derived, declared = (
            "full" if held else verify_tier.tier_for(
                files, hit.get("numstat"), repo, declared=floor,
                docs_globs=globs).tier
            for floor in (None, requested))
        runtime_md = any(verify_tier.runtime_doc(f) for f in files)
        run = auto_tier(settings, repo, req, derived, declared) if mode == "auto" \
            else verify_tier.resolve_tier(requested, declared)
        rid = str(req.get("id") or "")
        shadow = data.setdefault("shadow", {})
        if mode == "shadow" and rid and rid not in shadow and log is not None:
            log(f"router-shadow: {rid} requested={requested} derived={derived} "
                f"held={'yes' if held else 'no'} runtime-md={'yes' if runtime_md else 'no'}")
        if rid:
            shadow[rid] = {"repo": repo, "requested": requested, "derived": derived,
                           "held": held, "runtime_md": runtime_md, "mode": mode,
                           "run_tier": run, "files": len(files),
                           "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        if sd:
            _save(sd, data)
        return Route(requested, derived, run, files, held, runtime_md, mode)
    except Exception:                                                # noqa: BLE001
        return None


def is_fast(req: dict, settings=None, state_dir=None) -> bool:
    """The router-derived class of a request already routed on this install:
    True when the tier it will run is docs/skip (or targeted where
    targeted_auto allows it). Unknown requests are not fast. For the cloud
    lane's serve filter, which must refuse a request the router calls fast."""
    sd = state_dir if state_dir is not None else getattr(settings, "state_dir", None)
    rec = (_load(sd).get("shadow") or {}).get(str(req.get("id") or "")) if sd else None
    if not isinstance(rec, dict):
        return False
    run = rec.get("run_tier")
    return run in FAST_TIERS or (run == "targeted" and settings is not None
                                 and targeted_auto(settings, str(req.get("repo") or "")))
