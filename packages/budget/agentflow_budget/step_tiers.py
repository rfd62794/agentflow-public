"""Step tiers: which usage-ledger rows needed Claude or Devin, and the weekly share that did.

Robert, 2026-12-13: AgentFlow should lean on its deterministic core, free lanes and cheap
models, so Claude and Devin handle only design, hard bugs and final review. The step
inventory (docs/STEP_TIERS.md) gives every harness step one of three target tiers; this
module puts the same three tiers on the usage ledger so the share that still reaches
Claude or Devin can be read each week.

- tier **a**: no model. Scripts, cloud jobs, the deterministic steward, test machines.
- tier **b**: a cheap or free model. Free API tiers, local models, a cheap lane, Haiku.
- tier **c**: Claude (Opus, Sonnet, Fable) or Devin at its default model.
- **unknown**: a row the rules cannot place (no provider, model or known agent). Kept
  apart so a gap in the data never reads as progress.

Pure: no files, no clock. `agentflow usage tiers` (loop CLI) feeds it the ledger.
"""

from __future__ import annotations

from datetime import UTC, datetime

TIERS = ("a", "b", "c", "unknown")

TIER_NAMES = {"a": "no model", "b": "cheap or free model", "c": "Claude or Devin",
              "unknown": "unplaced"}

#: Providers whose rows are machine time, not a model: the Google Cloud test runs
#: (cloud_cost.py writes provider "gcp") and any scripted writer that names itself.
MACHINE_PROVIDERS = frozenset({"gcp", "cloud_run", "cloud-run", "script", "deterministic",
                               "steward", "github"})

#: Free-tier and local providers: the free lane's table (agentflow_free.client.PROVIDERS)
#: plus the local runtimes the provider layer plans (docs/plans/
#: 2026-12-13-free-and-local-provider-layer.md).
FREE_PROVIDERS = frozenset({"openrouter", "gemini", "groq", "vercel", "local", "ollama",
                            "llamacpp", "llama.cpp", "lmstudio"})

#: Lanes that are the cheap or free lane by name (dispatch logs `lane=cheap`; the free
#: lane's adapter writes `lane=free`).
CHEAP_LANES = frozenset({"cheap", "free"})

#: Agents whose runs are not Claude or Devin, for rows with no provider or model:
#: Aider and OpenCode drive free models, Antigravity drives Gemini. Matched as the whole
#: name or the name plus a host suffix (`aider-tower`).
NON_VENDOR_AGENTS = ("aider", "opencode", "agy", "antigravity")

#: Lanes that are programs (the agents registry's `deterministic` model).
MACHINE_LANES = frozenset({"deterministic"})

#: Moment actors that are programs. A moment from one of these is a tier-a step with no
#: ledger row of its own (a steward merge, a scheduled tick's verify claim).
DETERMINISTIC_ACTOR_PREFIXES = ("steward", "mh-", "script", "agentflow-tick", "cron",
                                "scheduler", "deterministic")

#: Moment kinds that are a step of work (not a balance reading or a free note).
STEP_MOMENT_KINDS = frozenset({"test_run", "review", "merge", "pr_open", "deploy",
                               "lane_end"})

def _non_vendor(agent: str) -> bool:
    return any(agent == a or agent.startswith(a + "-") for a in NON_VENDOR_AGENTS)


def tier_of(row: dict) -> str:
    """The tier of one normalized ledger row (see the module docstring).

    A Claude model is placed by its name before any lane, cost basis or provider rule:
    Claude reached through a free-lane row, OpenRouter, Bedrock or Vertex is still Claude.
    Haiku is the cheap lane's Claude and counts as tier b."""
    provider = str(row.get("provider") or "").strip().lower()
    model = str(row.get("model") or "").strip().lower()
    agent = str(row.get("agent") or "").strip().lower()
    lane = str(row.get("lane") or "").strip().lower()
    basis = str(row.get("cost_basis") or "").strip().lower()

    if provider in MACHINE_PROVIDERS or (not provider and lane in MACHINE_LANES):
        return "a"
    if "claude" in model:
        return "b" if "haiku" in model else "c"
    if lane in CHEAP_LANES or basis == "free" or provider in FREE_PROVIDERS:
        return "b"
    if provider in ("anthropic", "devin") or agent.startswith("devin"):
        return "c"
    if not provider and not model:
        if "claude" in agent:
            return "c"
        if _non_vendor(agent):
            return "b"
        return "unknown"
    # Another provider or model that is not Claude or Devin (an OpenAI or xAI model,
    # say): not tier c. Its dollars still show in the report's per-tier spend.
    return "b"


def moment_tier(moment: dict) -> str | None:
    """'a' for a step moment whose actor is a program, else None (a model agent's moment
    is already paid for by its ledger rows, so it is not counted twice)."""
    if str(moment.get("kind") or "") not in STEP_MOMENT_KINDS:
        return None
    actor = str(moment.get("actor") or "").strip().lower()
    if actor and actor.startswith(DETERMINISTIC_ACTOR_PREFIXES):
        return "a"
    return None


def week_start(dt: datetime, weeks_back: int = 0) -> datetime:
    """Monday 00:00 UTC of dt's ISO week, `weeks_back` weeks earlier."""
    from datetime import timedelta
    day = dt.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday(), weeks=weeks_back)


def week_of(dt: datetime) -> str:
    """ISO week label, e.g. 2026-W50, from a UTC time."""
    year, week, _ = dt.astimezone(UTC).isocalendar()
    return f"{year}-W{week:02d}"


def _empty() -> dict:
    return {t: {"steps": 0, "cost_usd": 0.0, "unpriced": 0, "by_basis": {}} for t in TIERS}


def tier_report(rows, moments=(), since: datetime | None = None,
                until: datetime | None = None) -> list[dict]:
    """One entry per ISO week, oldest first: steps and dollars per tier, and the share of
    each that reached tier c.

    A row is one step per call it records. A row's dollars are also split by cost basis
    (`by_basis`), since an API-price estimate of subscription use and a billed dollar are
    not the same money. Rows run through the ledger's
    own increments and lineage first, so a cumulative series counts by its growth. A step
    moment from a program actor adds a tier-a step. `share_c_steps` and `share_c_usd`
    leave the unknown tier out of the denominator and report it beside them, so
    unplaced rows neither hide nor inflate the tier-c share."""
    from agentflow_budget import usage_ledger as ul

    weeks: dict[str, dict] = {}

    def bucket(ts: str) -> dict | None:
        dt = ul.parse_ts(ts)
        if dt is None:
            return None
        if since is not None and dt < since:
            return None
        if until is not None and dt >= until:
            return None
        return weeks.setdefault(week_of(dt), _empty())

    for r in ul.resolve_lineage(ul.as_increments(rows or [])):
        b = bucket(r.get("ts", ""))
        if b is None:
            continue
        t = b[tier_of(r)]
        # normalize_row makes calls at least 1; as_increments zeroes it on a cumulative
        # series' later snapshots, so a running total counts its calls once.
        t["steps"] += int(r.get("calls") or 0)
        if r.get("cost_usd") is None:
            t["unpriced"] += 1
        else:
            t["cost_usd"] += float(r["cost_usd"])
            basis = str(r.get("cost_basis") or "unknown")
            t["by_basis"][basis] = t["by_basis"].get(basis, 0.0) + float(r["cost_usd"])

    for m in ul.latest_moments(moments or []):
        tier = moment_tier(m)
        if tier is None:
            continue
        b = bucket(m.get("ts", ""))
        if b is not None:
            b[tier]["steps"] += 1

    out = []
    for week in sorted(weeks):
        tiers = weeks[week]
        for t in tiers.values():
            t["cost_usd"] = round(t["cost_usd"], 6)
            t["by_basis"] = {k: round(v, 6) for k, v in sorted(t["by_basis"].items())}
        placed_steps = sum(tiers[t]["steps"] for t in ("a", "b", "c"))
        placed_usd = sum(tiers[t]["cost_usd"] for t in ("a", "b", "c"))
        out.append({
            "week": week, "tiers": tiers,
            "steps": placed_steps + tiers["unknown"]["steps"],
            "cost_usd": round(placed_usd + tiers["unknown"]["cost_usd"], 6),
            "share_c_steps": round(tiers["c"]["steps"] / placed_steps, 4)
            if placed_steps else None,
            "share_c_usd": round(tiers["c"]["cost_usd"] / placed_usd, 4)
            if placed_usd else None,
            "unknown_steps": tiers["unknown"]["steps"],
        })
    return out


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{x * 100:.0f}%"


def tier_report_text(weeks: list[dict]) -> str:
    """A fixed-width table, one line per week, newest last."""
    if not weeks:
        return "no usage rows or step moments in range"
    lines = ["week | steps a/b/c (?) | $ a/b/c (?) | to Claude/Devin: steps, $"]
    for w in weeks:
        t = w["tiers"]
        steps = "/".join(str(t[k]["steps"]) for k in ("a", "b", "c"))
        usd = "/".join(f"{t[k]['cost_usd']:.2f}" for k in ("a", "b", "c"))
        lines.append(f"{w['week']} | {steps} ({t['unknown']['steps']}) | {usd} "
                     f"({t['unknown']['cost_usd']:.2f}) | {_pct(w['share_c_steps'])}, "
                     f"{_pct(w['share_c_usd'])}")
    return "\n".join(lines)
