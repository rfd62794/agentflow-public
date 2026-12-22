"""Adapters from the stores AgentFlow already keeps (budget.json Claude usages, the
headless `claude -p` ledger, the free-lane call log, dispatch costs) to usage-ledger rows
and moments. The schema and the math are in usage_ledger.py; docs/USAGE_LEDGER.md.

Cost order (OSS_Genai_Prices_Ledger_Directive): a provider-reported cost is kept as it is;
an empty one is priced from the existing catalog where the adapter has one; only a cost
still empty after that is filled from the vendored genai-prices table, and only when the
caller passes that table (`genai=`, on unless `[usage] genai_prices = false`). Rows it
fills carry `cost_source: "genai-prices@<version>"`; with `genai=None` every adapter's
output is exactly what it was."""

from __future__ import annotations

from datetime import timezone

from . import genai_prices as _gp
from . import rollup as _rollup
from .usage_ledger import (_INT_FIELDS, _as_cost, local_ts, normalize_moment,
                           normalize_row, parse_ts)

# ---- adapters: the stores AgentFlow already keeps -----------------------------------------

_CLAUDE_KIND = {"interactive": "interactive", "overseer": "overseer",
                "dispatched": "lane", "loop": "routine", "subagent": "subagent"}


def _hour(ts) -> str:
    dt = parse_ts(ts)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H") if dt else ""


def _bucket(rows: list[dict]) -> list[dict]:
    """Sum rows sharing a row_id into one: counts and cost add, ts is the newest. Used to
    keep the ledger at one row per (agent, model, job, hour) instead of one per message -
    a re-collect of a still-open hour writes the same id with a newer ts and bigger
    totals, and latest_by_id keeps that one."""
    out: dict[str, dict] = {}
    for r in rows:
        b = out.get(r["row_id"])
        if b is None:
            out[r["row_id"]] = dict(r)
            continue
        for f in _INT_FIELDS:
            b[f] += r[f]
        b["calls"] += r["calls"]
        if r["cost_usd"] is not None:
            b["cost_usd"] = (b["cost_usd"] or 0.0) + r["cost_usd"]
        if r.get("list_value_usd"):
            b["list_value_usd"] = b.get("list_value_usd", 0.0) + r["list_value_usd"]
        if r.get("cost_source") and not b.get("cost_source"):
            b["cost_source"] = r["cost_source"]     # any filled part tags the bucket
        if r["quality"] == "estimated":
            b["quality"] = "estimated"
        if parse_ts(r["ts"]) > parse_ts(b["ts"]):
            b["ts"] = r["ts"]
    for b in out.values():
        if b["cost_usd"] is not None:
            b["cost_usd"] = round(b["cost_usd"], 6)
        if b.get("list_value_usd"):
            b["list_value_usd"] = round(b["list_value_usd"], 6)
    return list(out.values())


def _fill_claude(u: dict, prices: dict | None, genai,
                 provider: str = "anthropic") -> tuple[float | None, str, str]:
    """(cost_usd, cost_source, quality) for one Claude-shaped record with an empty cost:
    the catalog first (with genai on, its cache writes at the published cache-write rate,
    as rollup.claude_est_usd does), then genai-prices for a model the catalog does not
    price. A genai-prices fill is base tier and "estimated": the row it lands in is an
    hourly bucket or a whole run, many requests (directive step 4). Unmatched: None."""
    est, source = _rollup.claude_est_sourced(u, prices, genai)
    if est is not None:
        return est, source, ""
    if genai is None:
        return None, "", ""
    p = _gp.price(genai, provider, str(u.get("model") or ""), u.get("ts"),
                  input_tokens=_n(u.get("input_tokens")),
                  cache_write_tokens=_n(u.get("cache_creation_input_tokens")),
                  cache_read_tokens=_n(u.get("cache_read_input_tokens")),
                  output_tokens=_n(u.get("output_tokens")), single_request=False)
    if p is None:
        return None, "", ""
    return p.usd, p.source, "estimated"


def _n(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def from_claude_usages(usages, install: str, prices: dict | None = None,
                       lanes_by_job: dict[str, str] | None = None,
                       basis: str = "subscription", genai=None) -> list[dict]:
    """budget.json "usages" (one record per Claude transcript message, subagents included,
    lineage already resolved by agentflow_budget.lineage) as ledger rows, one per
    (agent node, model, job, UTC hour). cost_usd is the API-equivalent estimate from the
    model catalog; `basis` says how it is really paid. A row whose model the catalog does
    not price has cost_usd None (counted as unpriced), never a guess - unless `genai` (a
    genai_prices.PriceTable) prices it; see _fill_claude."""
    lanes_by_job = lanes_by_job or {}
    per_msg = []
    for u in usages or []:
        if not isinstance(u, dict) or not u.get("msg_id"):
            continue
        session = str(u.get("session_id") or "")
        agent_node = _rollup.claude_agent(u)
        kind = _CLAUDE_KIND.get(str(u.get("kind") or ""), str(u.get("kind") or ""))
        job = str(u.get("work_id") or "")
        model = str(u.get("model") or "")
        parent = str(u.get("parent_id") or "")
        if agent_node != session and session:
            parent = session      # a nested subagent node's parent is its session
        cost, cost_source, quality = _fill_claude(u, prices, genai)
        row = normalize_row({
            "row_id": f"claude:{install}:{agent_node}:{model}:{job}:{_hour(u.get('ts'))}",
            "ts": u.get("ts"), "source": "claude-transcript",
            "install": install, "agent": agent_node, "agent_kind": kind,
            "session": agent_node, "parent": parent,
            "job": job, "lane": lanes_by_job.get(job, ""),
            "provider": "anthropic", "model": model,
            "tokens_in": u.get("input_tokens"), "tokens_out": u.get("output_tokens"),
            "cache_read": u.get("cache_read_input_tokens"),
            "cache_write": u.get("cache_creation_input_tokens"),
            "cost_usd": cost, "cost_basis": basis,
            "cost_source": cost_source, "quality": quality,
        })
        if row:
            per_msg.append(row)
    return _bucket(per_msg)


def _headless_split(e: dict) -> tuple[int, int, int] | None:
    """(fresh input, cache write, cache read) of a ledger.jsonl entry, or None when the
    split is unknown. usage_from folds cache reads and writes into tokens_in, so an
    entry gives the split only when it also names `cache_write` / `cache_read` (or the
    transcript's `cache_creation_input_tokens` / `cache_read_input_tokens`)."""
    cw = e.get("cache_write", e.get("cache_creation_input_tokens"))
    cr = e.get("cache_read", e.get("cache_read_input_tokens"))
    if cw is None and cr is None:
        return None
    cw, cr = _n(cw), _n(cr)
    return max(0, _n(e.get("tokens_in")) - cw - cr), cw, cr


def _fill_headless(e: dict, prices: dict | None, genai) -> tuple[float | None, str, str]:
    """An empty headless cost, filled only when genai is on (so off stays byte-identical):
    catalog first, then genai-prices, base tier, "estimated" (one row is a whole run).
    An anthropic entry with no cache split is left unpriced: its tokens_in folds cache
    reads (0.1x input) in, and pricing them all at the input rate would overcount."""
    if genai is None:
        return None, "", ""
    provider = str(e.get("provider") or "")
    split = _headless_split(e)
    if split is None:
        if provider == "anthropic":
            return None, "", ""
        split = (_n(e.get("tokens_in")), 0, 0)
    fresh, cw, cr = split
    u = {"model": e.get("model"), "ts": e.get("ts"), "input_tokens": fresh,
         "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr,
         "output_tokens": e.get("tokens_out")}
    cost, source, _ = _fill_claude(u, prices, genai, provider=provider)
    if cost is None:
        return None, "", ""
    return cost, source or _gp.SOURCE_TAG, "estimated"


def from_headless_ledger(entries, install: str, prices: dict | None = None,
                         genai=None) -> list[dict]:
    """ledger.jsonl (agentflow_loop.ledger: `claude -p` review roles, chat, opencode).
    tokens_in there already folds cache in, so it is kept as tokens_in. The envelope's
    `total_cost_usd` is the provider-reported cost and is kept; an empty cost is filled
    only when `genai` is given (see _fill_headless). usage_from writes 0.0, not empty,
    for an envelope with no cost, so such a row is never filled."""
    out = []
    for i, e in enumerate(entries or []):
        if not isinstance(e, dict) or not e.get("ts"):
            continue
        e = {**e, "ts": local_ts(e.get("ts"))}
        cost, cost_source, quality = e.get("cost_usd"), "", ""
        if _as_cost(cost) is None:
            cost, cost_source, quality = _fill_headless(e, prices, genai)
        basis = str(e.get("cost_basis") or "unknown")
        if basis == "subscription-flat":
            basis = "subscription"
        agent = str(e.get("agent") or e.get("source") or "")
        row = normalize_row({
            "row_id": f"headless:{install}:{e.get('ts')}:{agent}:{e.get('task') or ''}:{i}",
            "ts": e.get("ts"), "source": "headless", "install": install,
            "agent": agent, "agent_kind": _headless_kind(agent),
            "session": str(e.get("session") or ""),
            "job": str(e.get("task") or ""), "provider": str(e.get("provider") or ""),
            "model": str(e.get("model") or ""), "tokens_in": e.get("tokens_in"),
            "tokens_out": e.get("tokens_out"), "cost_usd": cost,
            "cost_basis": basis, "cost_source": cost_source, "quality": quality,
        })
        if row:
            out.append(row)
    return out


def headless_sessions(entries) -> set[str]:
    """The transcript session ids of the runs ledger.jsonl records (entries written
    since usage_from kept the envelope's session_id). A `claude -p` run also leaves a
    transcript that budget.json reads, so collect drops those sessions' Claude
    usages and counts each run once, from the ledger line with its billed cost."""
    return {str(e.get("session")) for e in entries or []
            if isinstance(e, dict) and e.get("session")}


def without_sessions(usages, sessions: set[str]) -> list:
    """budget.json usages minus the ones whose session_id is in `sessions`."""
    if not sessions:
        return list(usages or [])
    return [u for u in usages or []
            if not (isinstance(u, dict) and str(u.get("session_id") or "") in sessions)]


def _headless_kind(agent: str) -> str:
    if "review" in agent:
        return "review"
    if agent == "chat":
        return "chat"
    return "lane"


def from_free_usage(entries, install: str, genai=None) -> list[dict]:
    """free/usage.jsonl call rows (OpenRouter, Groq, Vercel and the other free-lane
    providers), one row per (provider, model, kind, UTC hour). Balance probes are skipped.
    A call with `cost_usd` (OpenRouter reports it per call) counts as "credits"; the
    bucket's basis is "credits" when any call in it cost something, else "free".

    The cost a call carries is the provider's or the free inventory snapshot's
    (agentflow_free prices at write time). With `genai` given, a call with no cost is
    priced per call from genai-prices before bucketing - one call is one request, so
    tiers apply - and tagged cost_source. A filled cost is an API-equivalent figure, not
    money drawn: it goes to `list_value_usd` and the row's cost_usd (actual spend) stays
    $0, so it never turns the bucket's basis to "credits" (owner's recommendation rule,
    2026-12-12, decisions log)."""
    per_call, paid = [], {}
    for e in entries or []:
        if not isinstance(e, dict) or e.get("kind") == "credits" or not e.get("ts"):
            continue
        e = {**e, "ts": local_ts(e.get("ts"))}
        cost = _as_cost(e.get("cost_usd"))
        cost_source, list_value = "", None
        if cost is None and genai is not None:
            filled = _gp.fill_free_row(genai, e)
            if filled is not e:
                list_value, cost_source = _as_cost(filled.get("cost_usd")), filled["cost_source"]
                cost = 0.0 if list_value is not None else None
        provider = str(e.get("provider") or "")
        model = str(e.get("model") or "")
        kind = str(e.get("kind") or "")
        shadow = bool(e.get("shadow"))
        row = normalize_row({
            "row_id": f"free:{install}:{provider}:{model}:{kind}:{int(shadow)}:"
                      f"{_hour(e.get('ts'))}",
            "ts": e.get("ts"), "source": "free-lane", "install": install,
            "agent": "free-lane", "agent_kind": "review" if shadow else "lane",
            "lane": "free", "job": kind, "provider": provider, "model": model,
            "tokens_in": e.get("tokens_in"), "tokens_out": e.get("tokens_out"),
            "cost_usd": cost if cost is not None else 0.0, "cost_basis": "free",
            "cost_source": cost_source, "list_value_usd": list_value,
        })
        if row:
            per_call.append(row)
            if cost is not None and not cost_source:
                paid[row["row_id"]] = paid.get(row["row_id"], 0.0) + cost
    out = _bucket(per_call)
    for r in out:
        if round(paid.get(r["row_id"], 0.0), 6):     # reported money, not a filled estimate
            r["cost_basis"] = "credits"
    return out


def job_of(repo, file) -> str:
    """The job key a dispatch run and its transcripts share: the directive slug."""
    name = str(file or "")
    if name.endswith(".md"):
        name = name[:-3]
    if name.endswith("_Directive"):
        name = name[: -len("_Directive")]
    return name


def lanes_from_runs(runs) -> dict[str, str]:
    """{job: lane} from dispatch runs.jsonl / costs.jsonl records (newest wins)."""
    out = {}
    for r in runs or []:
        if isinstance(r, dict) and r.get("lane") and r.get("file"):
            out[job_of(r.get("repo"), r.get("file"))] = str(r["lane"])
    return out


def from_dispatch_costs(entries, install: str) -> tuple[list[dict], list[dict]]:
    """(rows, moments) from dispatch_logs/costs.jsonl. Each record is one finished
    dispatch run: a lane_start and a lane_end moment, plus a minutes row when the run's
    agent (Devin) is metered in minutes - tokens 0, cost unknown - so the run counts in
    the per-lane and per-job views even where no token figure exists yet."""
    rows, moments = [], []
    for e in entries or []:
        if not isinstance(e, dict) or not e.get("file"):
            continue
        raw_started = e.get("started")
        e = {**e, "started": local_ts(e.get("started")), "ended": local_ts(e.get("ended"))}
        job = job_of(e.get("repo"), e.get("file"))
        lane = str(e.get("lane") or "")
        agent = str(e.get("agent") or "")
        if e.get("started"):
            m = normalize_moment({"ts": e["started"], "kind": "lane_start",
                                  "install": install, "actor": agent, "lane": lane,
                                  "job": job, "ref": str(e.get("repo") or "")})
            if m:
                moments.append(m)
        if e.get("ended"):
            m = normalize_moment({"ts": e["ended"], "kind": "lane_end", "install": install,
                                  "actor": agent, "lane": lane, "job": job,
                                  "ref": str(e.get("repo") or ""),
                                  "note": str(e.get("outcome") or "")})
            if m:
                moments.append(m)
            row = normalize_row({
                "row_id": f"dispatch:{install}:{e.get('repo')}:{job}:{raw_started}",
                "ts": e["ended"], "source": "dispatch", "install": install,
                "agent": agent, "agent_kind": "lane", "job": job, "lane": lane,
                "provider": "devin" if "devin" in agent.lower() else "",
                "model": str(e.get("model") or ""), "cost_basis": "unknown",
            })
            if row:
                minutes = _as_cost(e.get("wall_minutes"))
                if minutes is not None:
                    row["minutes"] = round(max(0.0, minutes), 2)
                rows.append(row)
    return rows, moments
