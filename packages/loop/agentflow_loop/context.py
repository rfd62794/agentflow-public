"""The Smart Context Manager: tagged items, per-step needs, tiered assembly.

docs/directives/Context_Budget_Directive.md (1b, 3.6b): every item the harness can put
in front of a model carries one tag - `directive`, `floor`, `trajectory`, `test_output`,
`decision`, `mail`, `queue`, `note`. Each step kind declares the tags it needs in
docs/templates/context-needs.toml; `assemble` fills the step's token budget with tagged
items only - hot items first, then warm entries newest-first, then the cold fetches the
step names explicitly. Nothing untagged rides along.

The harness fully controls what a launched process sees (the beat, headless
specialists), so for them the manager IS the context. For an interactive session it can
only inject and advise: `nudge` is the one-line warning the UserPromptSubmit hook shows
past `session_soft`, and `over_hard` is what `agentflow decisions` lists past
`session_hard` - both read the small context-latest.json sidecar the budget refresh
writes, never the multi-MB ledger itself.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from pathlib import Path

from agentflow_loop.config import REPO_ROOT

TAGS = ("directive", "floor", "trajectory", "test_output", "decision",
        "mail", "queue", "note")
# Hot stays in context when the step needs it; warm entries are clipped one-liners
# (brief.turn_entry's shape); cold is fetched only when the step names it.
HOT = frozenset({"directive", "floor", "decision"})
COLD_PREFIX = "cold:"
CHARS_PER_TOKEN = 4              # the documented token estimate: len(text) / 4
NEEDS_FILE = Path(REPO_ROOT) / "docs" / "templates" / "context-needs.toml"
LATEST_FILE = "context-latest.json"

# The built-in table is the template file's content; it is kept in code too so a
# missing or malformed file degrades to the documented defaults, not to a crash.
_DEFAULT_NEEDS = {
    "build": ("directive", "floor", "trajectory"),
    "verify": ("floor", "test_output"),
    "beat": ("mail", "queue", "decision"),
    "review": ("directive", "test_output", "decision"),
}


@dataclass(frozen=True)
class Item:
    """One thing that could ride in a step's context. `weight` orders inside a tier
    (higher first); `ts` orders warm entries newest-first."""
    tag: str
    text: str
    ts: float = 0.0
    weight: float = 1.0


def needs_table(path: Path | None = None) -> dict[str, tuple[str, ...]]:
    """context-needs.toml as {step kind: (tag, ...)} - `cold = [...]` entries come
    back as "cold:<tag>". A missing/malformed file or section falls back to the
    built-in defaults; unknown tags are dropped, never smuggled in."""
    try:
        raw = tomllib.loads(Path(path or NEEDS_FILE).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        raw = {}
    out = {}
    for kind in set(_DEFAULT_NEEDS) | {k for k, v in raw.items() if isinstance(v, dict)}:
        section = raw.get(kind) if isinstance(raw.get(kind), dict) else {}
        wants = [t for t in (section.get("needs") or []) if t in TAGS]
        cold = [f"{COLD_PREFIX}{t}" for t in (section.get("cold") or []) if t in TAGS]
        out[kind] = tuple(wants + cold) or _DEFAULT_NEEDS.get(kind, ())
    return out


def needs(step_kind: str, table: dict | None = None) -> tuple[str, ...]:
    """The tags a step's context is assembled from ("cold:<tag>" marks a cold fetch)."""
    return (table or needs_table()).get(step_kind) or _DEFAULT_NEEDS.get(step_kind, ())


def estimate_tokens(text: str) -> int:
    """The documented estimate: len/4. It is an estimate - it sizes budgets, and a
    tokeniser would cost more than the precision buys."""
    return (len(text or "") + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def assemble(items, step_kind: str, budget_tokens: int, *, model: str = "",
             smart: dict | None = None) -> str:
    """The step's context as one string, tagged items only, at most budget_tokens
    (estimated, len/4). Order: hot items by weight, then warm entries newest-first,
    then the cold items the step names. An item that does not fit is skipped; one
    oversized item never starves the rest.

    `smart` is agentflow_budget.context.smart_ceilings' output: with
    [context] smart_size = true callers pass it and the ledger's measured ceiling
    for (model, step kind) replaces the configured budget where it exists.
    """
    if smart is not None:
        budget_tokens = int(smart.get((model, step_kind), budget_tokens))
    budget_chars = max(0, int(budget_tokens)) * CHARS_PER_TOKEN
    want = needs(step_kind)
    warm_tags = {t for t in want if not t.startswith(COLD_PREFIX)}
    cold_tags = {t[len(COLD_PREFIX):] for t in want if t.startswith(COLD_PREFIX)}
    picked = [i for i in items if i.tag in warm_tags or i.tag in cold_tags]
    hot = sorted((i for i in picked if i.tag in HOT and i.tag in warm_tags),
                 key=lambda i: -i.weight)
    warm = sorted((i for i in picked if i.tag in warm_tags and i.tag not in HOT),
                  key=lambda i: (-i.ts, -i.weight))
    cold = sorted((i for i in picked if i.tag in cold_tags), key=lambda i: -i.weight)
    parts, used = [], 0
    for item in hot + warm + cold:
        cost = len(item.text) + 1
        if used + cost > budget_chars:
            continue
        parts.append(item.text)
        used += cost
    return "\n".join(parts)


# ---- the interactive-session half: the nudge and the over-hard listing ---------------


def _policy(settings):
    """The [context] section's numbers; defaults when the section is absent."""
    return getattr(settings, "context", None) or _defaults()


def _defaults():
    from agentflow_loop.config import Context
    return Context()


def read_latest(state_dir) -> dict:
    """The context-latest.json sidecar ({project slug: {session, context, model, ts}})."""
    try:
        data = json.loads((Path(state_dir) / LATEST_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _fmt(n: int) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else (f"{n / 1e3:.0f}k" if n >= 1e3 else str(n))


def level(settings, rec: dict, *, now=None):
    """The shared (lvl, pct, window, source) decision (Context_Hook_Real_Window
    (3)) - the pure function lives in agentflow_budget.context so the
    statusline can call it without importing the loop; this resolves the
    [context] section from settings first."""
    from agentflow_budget.context import level as _level
    return _level(_policy(settings), rec, now=now)


def nudge(settings, slug: str, session_id: str | None = None) -> str | None:
    """The one line the prompt hook prepends when the newest session under `slug`
    is over its line - a percentage of the real window when the sidecar knows
    one, the fixed token line (marked) when it does not. None below the line or
    when nudge is off - the hook then says nothing, and it never says more than
    this one line."""
    policy = _policy(settings)
    if not policy.nudge:
        return None
    latest = read_latest(settings.state_dir)
    # The hook's own session when the sidecar knows it, else the project's newest
    # non-subagent session.
    rec = (latest.get(f"session:{session_id}") if session_id else None)         or latest.get(str(slug))
    if not rec:
        return None
    try:
        tokens = int(rec.get("context") or 0)
    except (TypeError, ValueError):
        return None
    hint = "`/compact` or `agentflow handoff --resume-brief` writes the resume brief"
    lvl, pct, window, source = level(settings, rec)
    if lvl == "ok":
        return None
    if source != "fixed" and pct is not None:
        of = f" of {_fmt(window)}" if window else ""
        if lvl == "hard":
            return (f"context {_fmt(tokens)}{of} ({pct:.0f}%) is past "
                    f"{policy.warn_pct}% of the window: {hint}")
        return f"context {_fmt(tokens)}{of} ({pct:.0f}%): {hint}"
    if lvl == "hard":                                    # window unknown:
        return (f"context {_fmt(tokens)} is over the hard line "
                f"({_fmt(policy.session_hard)}) (window unknown; fixed line): {hint}")
    return f"context {_fmt(tokens)} (window unknown; fixed line): {hint}"


def over_hard(settings) -> list[dict]:
    """Sessions over their hard line (one row per project): `agentflow decisions`
    lists them under 'waiting on you' - the human decides, the harness only says.
    Same level() the nudge and the statusline use: a real window judges by
    percent, an unknown one by the fixed token line."""
    out = []
    for slug, rec in sorted(read_latest(settings.state_dir).items()):
        if ":" in slug:                      # a per-session entry, not a project row
            continue
        try:
            tokens = int(rec.get("context") or 0)
        except (TypeError, ValueError):
            continue
        lvl, pct, _window, _source = level(settings, rec)
        if lvl == "hard":
            out.append({"slug": slug, "session": str(rec.get("session") or ""),
                        "context": tokens})
    return out


def _smart_hit(model: str, step: str, smart: dict) -> int | None:
    """The ledger's measured ceiling for (model, step): the exact key first,
    else the tightest same-step ceiling whose transcript model name contains
    the launched model string (the launcher says "sonnet", the transcript
    says "claude-sonnet-4-...")."""
    hit = smart.get((model, step))
    if hit is not None:
        return hit
    matches = [v for (m, s), v in smart.items()
               if s == step and model and model in m]
    return min(matches) if matches else None


def subagent_turns(settings, *, per_tokens: int = 5000, floor: int = 8,
                   model: str = "", step: str = "", smart: dict | None = None,
                   report: list | None = None) -> int:
    """A headless run's --max-turns from [context] subagent_max: the documented
    ratio of 1 turn per 5k tokens of context budget, floored at 8 turns so a tight
    budget still buys a usable run (60000 -> 12).

    With [context] smart_size = true and `smart` (agentflow_budget.context.
    smart_ceilings' output) the measured ceiling for (model, step) tightens -
    never loosens - the configured budget; the decision line goes on `report`
    so the launcher's log shows what Smart Size did before the run started.
    """
    try:
        tokens = int(_policy(settings).subagent_max)
    except (TypeError, ValueError):
        return floor
    if tokens <= 0:
        return floor
    if getattr(_policy(settings), "smart_size", False) and smart:
        hit = _smart_hit(model, step, smart)
        if hit is not None and hit < tokens:
            if report is not None:
                report.append(f"smart size: ({model}, {step}) ledger ceiling "
                              f"{hit} tokens under configured {tokens}; "
                              f"--max-turns {max(floor, hit // per_tokens)}")
            tokens = int(hit)
    return max(floor, tokens // per_tokens)
