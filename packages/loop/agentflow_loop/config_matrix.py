"""The install-knob matrix (docs/schemas/install-knob-matrix.json): which declared
agentflow.toml knobs an install publishes in its collective status document's
`config` block, and whether drift between installs is a warning or per-install
by design (Install_Config_Consistency_Directive - visibility, not alignment).

`build_block` is the one code path both sides share: collective.build publishes
its output, and doctor's install_config_checks resolves this install's knobs
through it before comparing against each peer's published ones. Every key
resolves to the EFFECTIVE setting - the consumer's defaults already applied -
because an unset knob is not "absent", it is the default silently doing its
work (the 2026-10-02 case: a verify recipe timeout nobody set still timed every
suite out at 1800s).

C2 discipline: the matrix is the allowlist - nothing outside it is ever read,
`publish: "digest"` rows cross as "sha256:<first 12>" of the value's canonical
JSON, and a "value"-tagged key that resolves to a non-scalar (or a long string
- paths and addresses are never short enums) falls back to its digest with a
log line, never publishing the object.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

from agentflow_loop.config import REPO_ROOT

log = logging.getLogger(__name__)

MATRIX_PATH = REPO_ROOT / "docs" / "schemas" / "install-knob-matrix.json"
#: A publish:"value" string longer than this is not a short enum - it digests.
_MAX_VALUE_STR = 80
_MISSING = object()


def _canonical(value) -> str:
    """Stable JSON for hashing: sorted keys, tight separators, objects by repr."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value) -> str:
    """`sha256:<first 12>` of the value's canonical JSON - compares, never names."""
    return "sha256:" + hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()[:12]


def load_matrix(path: Path | None = None) -> dict:
    """The declared matrix {"version", "knobs": [{key, expect, publish}]};
    {} when the file is missing or malformed - a broken matrix publishes an
    empty block rather than crashing the status build."""
    try:
        data = json.loads(Path(path or MATRIX_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def knobs_of(matrix: dict) -> list[dict]:
    """The valid knob rows of a loaded matrix (a row without a key is skipped)."""
    rows = matrix.get("knobs") if isinstance(matrix, dict) else None
    return [r for r in (rows or []) if isinstance(r, dict) and r.get("key")]


def matrix_version(matrix: dict) -> str:
    """sha256 (first 12) of the matrix's canonical JSON - the same declaration
    hashes identically on every checkout whatever line endings git wrote."""
    return hashlib.sha256(_canonical(matrix).encode("utf-8")).hexdigest()[:12] \
        if matrix else ""


# --- key resolution ------------------------------------------------------------
# Each key is <section>.<subkey>[...]. Sections whose consumers read a resolved
# or filtered value (not the raw key) get a special case; everything else is a
# walk over the loaded Settings - dict sections by key, dataclass sections by
# attribute - falling back to _default_for, the consumer's own default.


def _field(obj, key, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _walk(obj, parts) -> object:
    for part in parts:
        obj = _field(obj, part, _MISSING)
        if obj is _MISSING:
            return _MISSING
    return obj


def _mailbox_block(settings) -> dict:
    """The [mailbox] table of this install's config file - Settings deliberately
    does not carry it, so the resolver reads it the way mailbox_client does."""
    src = getattr(settings, "source", None)
    if not src:
        return {}
    try:
        from directive_queue_mcp import mailbox_client
        return mailbox_client.config_block({"AGENTFLOW_CONFIG": str(src)})
    except Exception:                                                    # noqa: BLE001
        return {}


def _resolve_recipe_timeout(settings, rest):
    """verify.recipes.<Repo>.timeout_s: the recipe's own timeout_s, else the
    verify() default - the same fallback verify._step_timeout applies."""
    if len(rest) != 3 or rest[2] != "timeout_s":
        return _MISSING
    cfg = getattr(settings, "verify", None) or {}
    recipes = cfg.get("recipes") if isinstance(cfg, dict) else None
    entry = recipes.get(rest[1]) if isinstance(recipes, dict) else None
    if isinstance(entry, dict) and entry.get("timeout_s") is not None:
        return entry["timeout_s"]
    from agentflow_loop import verify
    return verify.DEFAULT_TIMEOUT_S


def _resolve_special(settings, section, rest):
    """Sections whose effective value is computed, filtered, or lives outside
    Settings. Returns _MISSING for a key the special section does not know, so
    the caller can still publish null for it."""
    if section == "verify" and rest[:1] == ["recipes"]:
        return _resolve_recipe_timeout(settings, rest)
    if section == "verify" and rest == ["request_timeout"]:
        from agentflow_loop import verify_lane
        return verify_lane._request_timeout_s(settings)
    if section == "limits" and len(rest) == 1:
        # The floor the consumer reads is mode-adjusted (verify_lane._ram_floor
        # precedent): power.mode_limits first, the configured limits as fallback.
        lim = getattr(settings, "limits", None)
        try:
            from agentflow_loop import power
            lim = power.mode_limits(settings) or lim
        except Exception:                                                # noqa: BLE001
            pass
        return _field(lim, rest[0])
    if section == "kill" and len(rest) == 1:
        from agentflow_loop import kill
        return kill._kill_cfg(settings).get(rest[0], _MISSING)
    if section == "mailbox" and len(rest) == 1:
        block = _mailbox_block(settings)
        if rest[0] == "relay":
            from agentflow_loop import mailbox_relay
            return mailbox_relay.relay_branch(block, env={}) or None
        return block.get(rest[0])
    if section == "dispatch" and rest == ["claude_default_lane"]:
        cfg = getattr(settings, "dispatch", None) or {}
        lane = str(_field(cfg, "claude_default_lane", "sonnet") or "sonnet").lower()
        return lane if lane in ("haiku", "sonnet") else "sonnet"   # the consumer's filter
    if section == "schedule" and len(rest) == 1:
        # [schedule] lands as top-level Settings attributes, not a section dict.
        return _field(settings, rest[0], _MISSING)
    return _MISSING


def _default_for(key: str):
    """The consumer's own default for a knob absent from the install's config -
    the values directive_queue_mcp.config, wip.py, verify.py, verify_lane.py,
    free_run.py and the Settings dataclasses apply when the key is unset."""
    from agentflow_loop import config, verify_lane, wip
    static = {
        "verify.workers": "auto",                            # verify.worker_count
        "verify.accept_requests": False,                     # verify_lane._accepts_requests
        "verify.request_timeout": float(verify_lane.REQUEST_TIMEOUT_S),
        "verify_lane.enabled": False,                        # tick's lane gate
        "verify_lane.review": False,                         # tick's design-B gate
        "verify_lane.review_model": "sonnet",                # review_step
        "queue.max_depth": 2,                                # dq_config.queue_max_depth
        "queue.max_children": 4,                             # dq_config.queue_max_children
        "queue.max_subtasks_per_day": 6,                     # dq_config.queue_max_subtasks_per_day
        "queue.delegate": False,                             # dq_config.delegate_enabled
        "queue.commit_status": False,                        # dq_config.commit_status_enabled
        "queue.push_bookkeeping": False,                     # levels' bookkeeping sweep
        "queue.failover": False,                             # tick's failover gate
        "queue.roadblock_sweep": False,                      # tick's sweep gate
        "queue.prefer": (),                                  # dq_config.queue_prefer
        "dispatch.max_behind": 200,                          # dq_config.max_behind
        "dispatch.cheap_model": "",                          # dq_config.cheap_model
        "dispatch.default_model": "",                        # dq_config.default_model
        "dispatch.claude_default_lane": "sonnet",            # dq_config.claude_default_lane
        "wip.min_review_cap": wip.MIN_REVIEW_CAP,
        "wip.max_review_cap": wip.MAX_REVIEW_CAP,
        "wip.blocked_days": wip.BLOCKED_DAYS,
        "schedule.tick_minutes": 30,                         # config._read_schedule
        "schedule.quiet_hours": "22:00-07:00",               # config._read_schedule
        "pulse.levels": config.Pulse().levels,
        "pulse.max_tick_age_s": config.Pulse().max_tick_age_s,
        "context.session_soft": config.Context().session_soft,
        "context.session_hard": config.Context().session_hard,
        "context.beat_max": config.Context().beat_max,
        "review.enabled": False,                             # tick's precheck gate
        "audit.enabled": config.Audit().enabled,
        "janitor.enabled": False,                            # janitor's opt-in
        "propel.enabled": False,                             # propel's opt-in
        "collective.enabled": False,                         # levels._publish_collective
        "free.code_models": [],                              # free_run's lane list
        "free.aider_bin": "aider",                           # free_run's binary name
    }
    return static.get(key)


def resolve_value(settings, key: str):
    """The effective value of one matrix key on this install (defaults applied),
    or None when the key cannot resolve - which publishes as null, and a null
    compares as itself."""
    section, _, rest = key.partition(".")
    parts = [p for p in rest.split(".") if p]
    try:
        value = _resolve_special(settings, section, parts)
        if value is not _MISSING:
            return value
        if section == "schedule":           # top-level attrs, already tried above
            return _default_for(key)
        obj = getattr(settings, section, None)
        value = _walk(obj, parts) if parts else _MISSING
        return _default_for(key) if value is _MISSING else value
    except Exception:                                                      # noqa: BLE001
        return None


def _publishable(value) -> bool:
    """A `publish: "value"` scalar: bool/int/float/null, or a short enum string.
    Anything else - a dict, a list, a long or pathy string - digests instead."""
    if value is None or isinstance(value, (bool, int, float)):
        return True
    return isinstance(value, str) and len(value) <= _MAX_VALUE_STR


def build_block(settings, matrix: dict | None = None) -> dict:
    """{"matrix_version": <sha12>, "knobs": {<key>: <scalar or "sha256:...">}} -
    the `config` block collective.build publishes and install_config_checks
    compares peers against. Every matrix row publishes, resolved or null."""
    matrix = load_matrix() if matrix is None else matrix
    knobs = {}
    for row in knobs_of(matrix):
        key = str(row["key"])
        try:
            value = resolve_value(settings, key)
        except Exception as exc:                                         # noqa: BLE001
            log.warning("config matrix: %s unresolvable (%s)", key, exc)
            value = None
        if row.get("publish") == "value":
            if _publishable(value):
                knobs[key] = value
            else:
                log.warning("config matrix: %s tagged value resolves to %s - "
                            "publishing its digest", key, type(value).__name__)
                knobs[key] = _digest(value)
        else:
            knobs[key] = None if value is None else _digest(value)
    return {"matrix_version": matrix_version(matrix), "knobs": knobs}
