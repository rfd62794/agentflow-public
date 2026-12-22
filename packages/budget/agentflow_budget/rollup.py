"""Agent totals, build step 2: derived self vs incl.-children totals over v3 usage rows.

Spec docs/superpowers/specs/2026-09-23-agent-totals-lineage.md (T2, T5, T6, T10);
Agent_Totals_Rollup_Directive.md. Everything here is derived at read time from the rows:

- the agent tree follows each row's `parent_id` (a Claude subagent -> its session, a Devin
  run -> the actor that approved it);
- the work tree follows each row's `work_id` plus the queue's directive `Parent` links.

A total is a walk that collects a node's descendants and then sums every row whose own node
is in that set exactly once - nothing keeps a running counter, so a row can never be billed
twice (T2). Totals stay per source and per unit (T5): "1.2M units" and "42 min" are never
added together. est-USD is a comparison column from the model price catalog and always
renders "est." - Max-plan Claude usage is not billed per token, so summing it as money
spent would be a bug. A model the catalog does not price has no est-USD, never a guess.

Pure and dependency-free: callers pass rows, prices, parent links and budgets in.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_DATE_SUFFIX = re.compile(r"-\d{8}$")


@dataclass(frozen=True)
class Row:
    """One usage row reduced to what the rollup needs."""
    source: str                    # "claude" | "devin" | "openclaw" | ...
    agent: str                     # the agent/session this row's own spend belongs to
    parent: str                    # the spawning agent; "" = top-level
    work: str                      # the chargeback key (directive slug, session:<id>, ...)
    unit: str                      # what `amount` counts ("units", "min", "calls")
    amount: float
    est_usd: float | None = None   # None = no price known for this row
    confidence: str = ""           # "linked" | "inferred" | ""
    cost_source: str = ""          # "" = catalog only; "genai-prices@0.3.0" when it filled


@dataclass
class SourceTotal:
    unit: str
    amount: float = 0.0
    est_usd: float = 0.0
    unpriced: int = 0              # rows with no est-USD (unknown model)
    rows: int = 0

    def add(self, row: Row) -> None:
        self.amount += row.amount
        self.rows += 1
        if row.est_usd is None:
            self.unpriced += 1
        else:
            self.est_usd += row.est_usd


@dataclass
class Totals:
    """Per-source totals. Deliberately no grand total across sources (T5)."""
    by_source: dict[str, SourceTotal] = field(default_factory=dict)

    def add(self, row: Row) -> None:
        key = f"{row.source}/{row.unit}"
        self.by_source.setdefault(key, SourceTotal(row.unit)).add(row)

    def merge(self, other: "Totals") -> None:
        for key, s in other.by_source.items():
            t = self.by_source.setdefault(key, SourceTotal(s.unit))
            t.amount += s.amount
            t.est_usd += s.est_usd
            t.unpriced += s.unpriced
            t.rows += s.rows

    @property
    def weight(self) -> float:
        """For sorting only - never displayed (sources do not sum, T5)."""
        return sum(s.amount for s in self.by_source.values())

    def to_dict(self) -> dict:
        return {k: {"unit": s.unit, "amount": s.amount, "rows": s.rows,
                    "est_usd": None if s.unpriced == s.rows else s.est_usd,
                    "unpriced": s.unpriced}
                for k, s in sorted(self.by_source.items())}

    @property
    def rows(self) -> int:
        return sum(t.rows for t in self.by_source.values())


# ---- prices (est-USD) -------------------------------------------------------------------

def prices_from_catalog(catalog: dict | None) -> dict[str, dict]:
    """{model id: {"input", "cached", "output"}} dollars per million tokens, from the
    models catalog's to_dict() shape. Variants without an input or output price are left
    out (no price, no est-USD); a free variant prices at zero."""
    out: dict[str, dict] = {}
    for fam in (catalog or {}).get("families") or []:
        for v in (fam or {}).get("variants") or []:
            if not isinstance(v, dict) or not v.get("id"):
                continue
            if v.get("free"):
                out[str(v["id"])] = {"input": 0.0, "cached": 0.0, "output": 0.0}
                continue
            inp, outp = v.get("input_per_mtok"), v.get("output_per_mtok")
            if inp is None or outp is None:
                continue
            cached = v.get("cached_per_mtok")
            out[str(v["id"])] = {"input": float(inp), "output": float(outp),
                                 "cached": float(cached if cached is not None else inp)}
    return out


# {id(prices): (prices, lowered)} - one lower-cased table per prices object.
# The strong ref keeps id() honest: a dict cannot be collected while its entry
# lives, so an id can never be recycled onto a different prices object. Bounded
# at _PRICES_LOWER_CAP - a caller cycling through many distinct prices dicts
# never grows it past that.
_PRICES_LOWER_CAP = 8
_prices_lower: dict[int, tuple[dict, dict]] = {}


def _lowered_prices(prices: dict) -> dict:
    """`{k.lower(): v}` built once per prices object - rebuilding it per
    price_for call was 14% of a redispatch row's core (py-spy 2026-11-23).
    Keyed by identity: prices dicts are rebuilt per refresh, never mutated in
    place, so a same-object hit is always the same content."""
    key = id(prices)
    hit = _prices_lower.get(key)
    if hit is not None and hit[0] is prices:
        return hit[1]
    lowered = {k.lower(): v for k, v in prices.items()}
    if len(_prices_lower) >= _PRICES_LOWER_CAP:
        _prices_lower.clear()
    _prices_lower[key] = (prices, lowered)
    return lowered


def price_for(model: str, prices: dict[str, dict] | None) -> dict | None:
    """Exact id, then case-insensitive, then with a trailing -YYYYMMDD stripped. Never a
    prefix or family match: a near-miss would price one model as another."""
    if not model or not prices:
        return None
    if model in prices:
        return prices[model]
    lower = _lowered_prices(prices)
    for cand in (model.lower(), _DATE_SUFFIX.sub("", model.lower())):
        if cand in lower:
            return lower[cand]
    return None


def claude_est_usd(row: dict, prices: dict[str, dict] | None, genai=None) -> float | None:
    """API-equivalent dollars for one Claude row. Cache writes price at the input rate,
    cache reads at the cached rate - a comparison figure, labeled est. wherever shown.

    `genai` (a genai_prices.PriceTable, unless `[usage] genai_prices = false`) fills the
    one rate the catalog leaves empty: cache writes at Anthropic's published cache-write
    rate in force at the row's ts (5 minute, or 1 hour for tokens a `cache_creation`
    split names). Base tier only. With genai None the result is unchanged."""
    return claude_est_sourced(row, prices, genai)[0]


def claude_est_sourced(row: dict, prices: dict[str, dict] | None,
                       genai=None) -> tuple[float | None, str]:
    """(claude_est_usd, cost_source): the source is genai_prices.SOURCE_TAG when the
    genai table filled the cache-write rate, else "". Shared by the spend rollup
    (claude_rows) and the usage ledger (usage_adapters.from_claude_usages)."""
    p = price_for(str(row.get("model") or ""), prices)
    if p is None:
        return None, ""
    cw = int(row.get("cache_creation_input_tokens") or 0)
    if genai is not None and cw:
        written = _genai_cache_write(row, cw, genai)
        if written is not None:
            return (int(row.get("input_tokens") or 0) * p["input"] + written
                    + int(row.get("cache_read_input_tokens") or 0) * p["cached"]
                    + int(row.get("output_tokens") or 0) * p["output"]) / 1e6, genai_source()
    fresh = int(row.get("input_tokens") or 0) + cw
    return (fresh * p["input"] + int(row.get("cache_read_input_tokens") or 0) * p["cached"]
            + int(row.get("output_tokens") or 0) * p["output"]) / 1e6, ""


def genai_source() -> str:
    from .genai_prices import SOURCE_TAG
    return SOURCE_TAG


def _genai_cache_write(row: dict, cw: int, genai) -> float | None:
    """cw tokens x $/Mtok from genai-prices, or None (unmatched, or a rate missing)."""
    from .genai_prices import cache_write_rate
    model, ts = str(row.get("model") or ""), row.get("ts")
    split = row.get("cache_creation") if isinstance(row.get("cache_creation"), dict) else {}
    one_h = int(split.get("ephemeral_1h_input_tokens") or 0)
    five_m = cw - one_h if one_h <= cw else 0
    r5 = cache_write_rate(genai, model, ts) if five_m else 0.0
    r1 = cache_write_rate(genai, model, ts, one_hour=True) if one_h else 0.0
    if r5 is None or r1 is None:
        return None
    return five_m * r5 + min(one_h, cw) * r1


# ---- row adapters -----------------------------------------------------------------------

def claude_agent(row: dict) -> str:
    """The node a Claude row's own spend belongs to. A nested subagent's transcript carries
    its spawning session's id, so its row names the transcript in `agent` and the node is
    "S/agent-<id>"; rows scanned before that field existed share "S/subagents". Every
    other row is its own session."""
    session = str(row.get("session_id") or "?")
    parent = str(row.get("parent_id") or "")
    if parent and parent == session:
        return f"{session}/{row.get('agent') or 'subagents'}"
    return session


def claude_rows(usages: list[dict], prices: dict[str, dict] | None = None,
                include_inferred: bool = True, genai=None) -> list[Row]:
    """Rows from budget.json's "usages". `include_inferred=False` drops time-overlap links
    (T3 audit) - the row stays, top-level, so no units are lost. `genai`: see
    claude_est_usd (None = off, the default)."""
    out = []
    for u in usages or []:
        if not isinstance(u, dict):
            continue
        parent = str(u.get("parent_id") or "")
        conf = str(u.get("parent_confidence") or "")
        if conf == "inferred" and not include_inferred:
            parent, conf = "", ""
        agent = claude_agent({**u, "parent_id": parent})
        work = str(u.get("work_id") or "") or f"session:{u.get('session_id') or '?'}"
        est, cost_source = claude_est_sourced(u, prices, genai)
        out.append(Row(source=str(u.get("source") or "claude"), agent=agent, parent=parent,
                       work=work, unit="units", amount=float(u.get("units") or 0.0),
                       est_usd=est, confidence=conf, cost_source=cost_source))
    return out


def devin_rows(runs: list[dict]) -> list[Row]:
    """Rows from dispatch run records already carrying lineage and minutes:
    {"repo", "file", "started", "minutes", "parent_id", "work_id"} (lineage.devin fills
    the last two). Each run is its own agent node under its approver. est-USD is absent -
    run records carry no price; Devin's accrued dollars come from its credit ledger."""
    out = []
    for r in runs or []:
        if not isinstance(r, dict):
            continue
        work = str(r.get("work_id") or "")
        started = str(r.get("started") or "?")
        out.append(Row(source="devin", agent=f"devin:{work or r.get('file') or '?'}@{started}",
                       parent=str(r.get("parent_id") or ""), work=work, unit="min",
                       amount=float(r.get("minutes") or 0.0), est_usd=None,
                       confidence="linked" if r.get("parent_id") else ""))
    return out


# ---- trees ------------------------------------------------------------------------------

def _descendants(root: str, children: dict[str, set[str]]) -> set[str]:
    seen, stack = {root}, [root]
    while stack:
        for child in children.get(stack.pop(), ()):
            if child not in seen:                  # a cycle in bad data ends here
                seen.add(child)
                stack.append(child)
    return seen


def agent_children(rows: list[Row]) -> dict[str, set[str]]:
    kids: dict[str, set[str]] = {}
    for r in rows:
        if r.parent and r.parent != r.agent:
            kids.setdefault(r.parent, set()).add(r.agent)
    return kids


def work_children(rows: list[Row], parents: dict[str, str] | None = None) -> dict[str, set[str]]:
    """Work nodes link child -> parent through the queue's Parent (by directive slug)."""
    kids: dict[str, set[str]] = {}
    for child, parent in (parents or {}).items():
        if parent and parent != child:
            kids.setdefault(parent, set()).add(child)
    return kids


class Tree:
    """Each node's own rows totalled once, then incl. children = the merge of the own
    totals over the node's descendants. Every row sits in exactly one node's own total,
    and a descendant set holds each node once, so no row is ever billed twice (T2)."""

    def __init__(self, rows: list[Row], key, children: dict[str, set[str]]):
        self.children = children
        self.own: dict[str, Totals] = {}
        for r in rows:
            self.own.setdefault(key(r), Totals()).add(r)
        self._incl: dict[str, Totals] = {}

    def totals(self, node: str) -> tuple[Totals, Totals]:
        if node not in self._incl:
            incl = Totals()
            for n in _descendants(node, self.children):
                if n in self.own:
                    incl.merge(self.own[n])
            self._incl[node] = incl
        return self.own.get(node, Totals()), self._incl[node]


def agent_tree(rows: list[Row]) -> Tree:
    return Tree(rows, lambda r: r.agent, agent_children(rows))


def work_tree(rows: list[Row], parents: dict[str, str] | None = None) -> Tree:
    return Tree(rows, lambda r: r.work, work_children(rows, parents))


def agent_totals(rows: list[Row], agent: str) -> tuple[Totals, Totals]:
    """(self, incl. children) for one agent node."""
    return agent_tree(rows).totals(agent)


def work_totals(rows: list[Row], work: str,
                parents: dict[str, str] | None = None) -> tuple[Totals, Totals]:
    """(self, incl. children) for one work node - a directive's own runs and in-run
    subagents, then every child directive under it."""
    return work_tree(rows, parents).totals(work)


def agent_roots(rows: list[Row]) -> list[str]:
    """Top-level agent nodes: parents that are nobody's child, plus parentless agents."""
    nodes = {r.agent for r in rows} | {r.parent for r in rows if r.parent}
    kids = agent_children(rows)
    child_nodes = set().union(*kids.values()) if kids else set()
    roots = nodes - child_nodes
    if not roots and nodes:                        # everything is in a cycle
        roots = {min(nodes)}
    return sorted(roots)


# ---- rendering --------------------------------------------------------------------------

def fmt_amount(amount: float, unit: str) -> str:
    if unit == "min":
        return f"{amount:.0f} min"
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if amount >= div:
            return f"{amount / div:.1f}{suffix} {unit}"
    return f"{amount:.0f} {unit}"


def fmt_usd(t: SourceTotal) -> str:
    """Always "est." (T5). Unknown prices say so instead of reading as $0."""
    if t.unpriced == t.rows:
        return "est. n/a"
    text = f"est. ${t.est_usd:,.2f}"
    return text + f" (+{t.unpriced} unpriced)" if t.unpriced else text


def fmt_totals(t: Totals) -> str:
    if not t.by_source:
        return "nothing recorded"
    parts = []
    for key in sorted(t.by_source):
        s = t.by_source[key]
        parts.append(f"{key.split('/')[0]} {fmt_amount(s.amount, s.unit)} {fmt_usd(s)}")
    return "; ".join(parts)


def spent_line(rows: list[Row], work: str, parents: dict[str, str] | None = None) -> str:
    """The queue-side status-log summary (T6): the whole child tree, per source."""
    _, incl = work_totals(rows, work, parents)
    return "spent: " + fmt_totals(incl)


def tree_lines(rows: list[Row], limit: int = 20) -> list[str]:
    """agent -> children -> sources, biggest roots first; self and incl. children side by side."""
    tree = agent_tree(rows)
    kids = tree.children

    def weight(node: str) -> float:
        return tree.totals(node)[1].weight

    lines: list[str] = []

    def walk(node: str, depth: int, seen: set[str]) -> None:
        own, incl = tree.totals(node)
        pad = "  " * depth
        lines.append(f"{pad}{node[:40]}")
        lines.append(f"{pad}  self:           {fmt_totals(own)}")
        if kids.get(node):
            lines.append(f"{pad}  incl. children: {fmt_totals(incl)}")
        for child in sorted(kids.get(node, ()), key=weight, reverse=True):
            if child not in seen:
                walk(child, depth + 1, seen | {child})

    for root in sorted(agent_roots(rows), key=weight, reverse=True)[:limit]:
        walk(root, 0, {root})
    return lines


def agent_table(rows: list[Row], limit: int = 15) -> list[dict]:
    """The /budget agent table: top-level agents, self and incl. children per source,
    as plain dicts the web page renders (it never scans transcripts itself)."""
    tree = agent_tree(rows)
    out = []
    for root in sorted(agent_roots(rows), key=lambda n: tree.totals(n)[1].weight,
                       reverse=True)[:limit]:
        own, incl = tree.totals(root)
        out.append({"agent": root, "children": len(tree.children.get(root, ())),
                    "self": fmt_totals(own), "incl": fmt_totals(incl),
                    "self_by_source": own.to_dict(), "incl_by_source": incl.to_dict()})
    return out


def directive_lines(rows: list[Row], parents: dict[str, str] | None = None,
                    only: str | None = None, limit: int = 20) -> list[str]:
    """Per-work-item cost: self and incl. children (child directives, retries, subagents).
    Only directive work (not session:/loop: buckets) unless `only` names one."""
    works = {r.work for r in rows if r.work} | set(parents or {})
    if only:
        works = {w for w in works if w == only}
    else:
        works = {w for w in works if ":" not in w}
    tree = work_tree(rows, parents)
    scored = []
    for w in works:
        own, incl = tree.totals(w)
        scored.append((incl.weight, w, own, incl))
    lines = []
    for _, w, own, incl in sorted(scored, key=lambda t: (-t[0], t[1]))[:limit]:
        lines.append(w)
        lines.append(f"  self:           {fmt_totals(own)}")
        if incl.rows != own.rows:
            lines.append(f"  incl. children: {fmt_totals(incl)}")
    return lines


# ---- remaining budget (T10) -------------------------------------------------------------

@dataclass(frozen=True)
class Remaining:
    actor: str
    budget_usd: float
    accrued_usd: float | None      # None = no accrual source known

    @property
    def remaining_usd(self) -> float | None:
        return None if self.accrued_usd is None else self.budget_usd - self.accrued_usd

    def line(self) -> str:
        if self.accrued_usd is None:
            return (f"{self.actor}: budget ${self.budget_usd:,.2f}, accrued unknown "
                    "- remaining not computed")
        rem = self.remaining_usd
        tail = " (over budget)" if rem < 0 else ""
        return (f"{self.actor}: remaining ${rem:,.2f} of ${self.budget_usd:,.2f} "
                f"(accrued est. ${self.accrued_usd:,.2f}){tail}")


def remaining(budgets: dict[str, float], accrued: dict[str, float | None]) -> list[Remaining]:
    """One Remaining per configured budget; an actor with no budget gets no line
    (absent = uncapped, the same posture as today)."""
    out = []
    for actor in sorted(budgets):
        try:
            usd = float(budgets[actor])
        except (TypeError, ValueError):
            continue
        out.append(Remaining(actor, usd, accrued.get(actor)))
    return out
