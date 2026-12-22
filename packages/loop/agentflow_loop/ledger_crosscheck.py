"""Report-only cross-checks of the usage ledger against independent counts (trial).

OSS_Ledger_Cross_Checks_Directive. Nothing else checks the ledger against a count it did
not make. Three doctor rows, all behind `[ledger_check] enabled = true` (default off: no
row at all), all warn-level at worst and never a doctor failure, and none of them changes
a ledger row, a cost, a route or a run:

1. **ccusage** (external CLI, MIT, pin 20.1.3): `[ledger_check] ccusage_cli` names the
   binary (empty = "not installed", one info row). It runs
   `<cli> claude daily --json --offline --timezone UTC --since D --until D` (offline: its
   own cached prices, no fetch, and no usage ping) and compares per UTC day the input,
   output, cache read and cache write tokens with the ledger's Claude rows
   (`claude-transcript` and `headless`). A day off by more than `tolerance_pct`
   (default 5) warns. Cost is shown, never compared: ccusage prices from its own
   LiteLLM revision. Never `npx`, never a download from code. The window is the last
   `days` (default 7) whole UTC days: today is still being collected. Skipped on the
   pulse (a subprocess per minute is not report-only in cost).
2. **Claude Code telemetry**: see ledger_crosscheck_otel (console exporter dropped under
   `claude -p`, so the row reads a configured OTLP JSON capture, if any).
3. **LiteLLM context windows** (vendored data, never the package): free inventory models
   whose `context` is unknown (counted as fits by routing today) or differs from LiteLLM
   by more than 10%, listed by id. agentflow_free.litellm_context.

Free-tier rows (cost 0.0 with a separate list value) are never judged: no cost is
compared here at all. `uv run python -m agentflow_loop.ledger_crosscheck measure
--state-dir DIR` prints the full comparison, read-only.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from agentflow_loop import ledger_crosscheck_otel as otel

SECTION = "ledger_check"
PREFIX = "ledger check:"
CCUSAGE_PIN = "20.1.3"
DEFAULTS = {"enabled": False, "ccusage_cli": "", "tolerance_pct": 5.0, "days": 7,
            "timeout_s": 120, "otel_jsonl": "", "context_tolerance_pct": 10.0}
CLAUDE_SOURCES = ("claude-transcript", "headless")
FIELDS = ("input", "output", "cache_read", "cache_write")
_CC_KEYS = {"input": "inputTokens", "output": "outputTokens",
            "cache_read": "cacheReadTokens", "cache_write": "cacheCreationTokens"}
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_LIST_MAX = 12


# ---- config -----------------------------------------------------------------------------

def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def config(settings) -> dict:
    """`[ledger_check]` merged over the defaults; unreadable numbers keep the default."""
    raw = getattr(settings, SECTION, None)
    raw = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    out["enabled"] = _truthy(raw.get("enabled", False))
    for key in ("ccusage_cli", "otel_jsonl"):
        out[key] = str(raw.get(key) or "").strip()
    for key, cast in (("tolerance_pct", float), ("context_tolerance_pct", float),
                      ("days", int), ("timeout_s", int)):
        try:
            value = cast(raw.get(key, DEFAULTS[key]))
            out[key] = value if value > 0 else DEFAULTS[key]
        except (TypeError, ValueError):
            pass
    return out


# ---- ccusage ----------------------------------------------------------------------------

def window(days: int, now: datetime | None = None) -> list[str]:
    """The last `days` whole UTC days, oldest first (today excluded)."""
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    return [(today - timedelta(days=n)).isoformat() for n in range(days, 0, -1)]


# Package runners fetch and run code from the network; ccusage must be an installed binary.
LAUNCHERS = frozenset({"npx", "pnpx", "bunx", "npm", "pnpm", "yarn", "bun", "deno"})


def is_launcher(cli: str) -> bool:
    """True when `cli` names a package runner (npx, bunx, ...) rather than ccusage itself."""
    stem = Path(str(cli).strip()).name.lower()
    for ext in (".cmd", ".exe", ".ps1", ".bat"):
        stem = stem.removesuffix(ext)
    return stem in LAUNCHERS


def ccusage_argv(cli: str, since: str, until: str) -> list[str]:
    return [cli, "claude", "daily", "--json", "--offline", "--timezone", "UTC",
            "--since", since, "--until", until]


def _run(argv: list[str], timeout: int) -> tuple[int, str, str]:
    env = {**os.environ, "DO_NOT_TRACK": "1"}
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", check=False,
                              errors="replace", timeout=timeout, env=env,
                              stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return -1, "", f"timed out after {timeout}s"
    except OSError as exc:
        return -1, "", f"could not start: {exc}"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _int(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def parse_ccusage(text: str) -> dict[str, dict]:
    """`ccusage claude daily --json` as {date: {input, output, cache_read, cache_write,
    cost}}. Rows are keyed `date` (focused report) or `period` (unified)."""
    data = json.loads(text)
    out: dict[str, dict] = {}
    for row in (data or {}).get("daily") or []:
        if not isinstance(row, dict):
            continue
        day = str(row.get("date") or row.get("period") or "")[:10]
        if not day:
            continue
        d = out.setdefault(day, {f: 0 for f in FIELDS} | {"cost": 0.0})
        for field, key in _CC_KEYS.items():
            d[field] += _int(row.get(key))
        try:
            d["cost"] += float(row.get("totalCost") or 0)
        except (TypeError, ValueError):
            pass
    return out


def ledger_days(rows, days: list[str]) -> dict[str, dict]:
    """The ledger's Claude rows per UTC day. A headless row folds its cache reads and
    writes into tokens_in (ledger.usage_from), so its input goes to `folded`."""
    from agentflow_budget import usage_ledger as ul
    wanted = set(days)
    out = {day: {f: 0 for f in FIELDS} | {"folded": 0, "cost": 0.0} for day in days}
    for row in ul.latest_by_id(rows):
        if row.get("provider") != "anthropic" or row.get("source") not in CLAUDE_SOURCES:
            continue
        ts = ul.parse_ts(row.get("ts"))
        day = ts.astimezone(UTC).date().isoformat() if ts else ""
        if day not in wanted:
            continue
        d = out[day]
        if row["source"] == "headless" and not (row["cache_read"] or row["cache_write"]):
            d["folded"] += row["tokens_in"]
        else:
            d["input"] += row["tokens_in"]
        d["output"] += row["tokens_out"]
        d["cache_read"] += row["cache_read"]
        d["cache_write"] += row["cache_write"]
        d["cost"] += row["cost_usd"] or 0.0
    return out


def compare_days(ledger: dict[str, dict], cc: dict[str, dict],
                 tolerance_pct: float) -> list[dict]:
    """One entry per day either side has: the compared figures, each field's percent
    difference (relative to ccusage) and the fields over the tolerance. A day with
    headless tokens of unknown cache split compares input + cache together."""
    zero = {f: 0 for f in FIELDS} | {"folded": 0, "cost": 0.0}
    out = []
    for day in sorted(set(ledger) | set(cc)):
        mine, theirs = ledger.get(day, zero), cc.get(day, zero)
        if not any(mine[f] for f in (*FIELDS, "folded")) and not any(theirs[f] for f in FIELDS):
            continue
        if mine["folded"]:
            pairs = {"input+cache": (sum(mine[f] for f in ("input", "cache_read", "cache_write"))
                                     + mine["folded"],
                                     sum(theirs[f] for f in ("input", "cache_read", "cache_write"))),
                     "output": (mine["output"], theirs["output"])}
        else:
            pairs = {f: (mine[f], theirs[f]) for f in FIELDS}
        pcts = {f: round(otel.pct_diff(a, b), 1) for f, (a, b) in pairs.items()}
        out.append({"day": day, "pairs": pairs, "pcts": pcts,
                    "over": [f for f, p in pcts.items() if p > tolerance_pct],
                    "ledger_cost": round(mine["cost"], 4), "ccusage_cost": round(theirs["cost"], 4)})
    return out


def ccusage_rows(cfg: dict, state_dir, *, now=None, runner=None, which=None,
                 pulse: bool = False) -> list[tuple[bool, str]]:
    cli = cfg["ccusage_cli"]
    if not cli:
        return [(True, f"{PREFIX} ccusage: not installed ([{SECTION}] ccusage_cli is empty; "
                       f"pin {CCUSAGE_PIN})")]
    if is_launcher(cli):
        return [(True, f"{PREFIX} ccusage: refused [{SECTION}] ccusage_cli = {cli!r}: a "
                       "package runner downloads code; name an installed ccusage binary")]
    if pulse:
        return [(True, f"{PREFIX} ccusage: skipped on the pulse (run `agentflow doctor`)")]
    resolved = (which or shutil.which)(cli)
    if not resolved:
        return [(True, f"{PREFIX} ccusage: {cli} not found on this machine")]
    days = window(cfg["days"], now)
    rc, out, err = (runner or _run)(ccusage_argv(resolved, days[0], days[-1]), cfg["timeout_s"])
    if rc != 0:
        return [(True, f"{PREFIX} ccusage: exit {rc}: {(err or out).strip()[:160]}")]
    try:
        cc = parse_ccusage(out)
    except (ValueError, TypeError, AttributeError) as exc:
        return [(True, f"{PREFIX} ccusage: unreadable --json output ({exc})")]
    from agentflow_loop import usage_ledger_io
    result = compare_days(ledger_days(usage_ledger_io.read_rows(state_dir), days), cc,
                          cfg["tolerance_pct"])
    off = [r for r in result if r["over"]]
    rows = [(True, f"{PREFIX} ccusage: {len(result)} of {len(days)} UTC day(s) with Claude "
                   f"use, {len(result) - len(off)} within {cfg['tolerance_pct']:g}% "
                   f"({days[0]}..{days[-1]})")]
    for r in off:
        parts = ", ".join(f"{f} ledger {r['pairs'][f][0]:,} vs ccusage {r['pairs'][f][1]:,} "
                          f"({r['pcts'][f]:g}%)" for f in r["over"])
        rows.append((False, f"{PREFIX} ccusage: {r['day']} {parts}; cost ledger "
                            f"${r['ledger_cost']:.2f} / ccusage ${r['ccusage_cost']:.2f} "
                            "(shown, not compared)"))
    return rows


# ---- LiteLLM context windows ------------------------------------------------------------

def _ids(items) -> str:
    shown = [f"{p}:{m}" for p, m, *_ in items[:_LIST_MAX]]
    more = len(items) - len(shown)
    return ", ".join(shown) + (f" (+{more} more)" if more > 0 else "")


def context_rows(cfg: dict, state_dir, *, inventory_doc=None, data=None) -> list[tuple[bool, str]]:
    from agentflow_free import litellm_context
    if data is None:
        try:
            data = litellm_context.load()
        except litellm_context.ContextDataError as exc:
            return [(False, f"{PREFIX} context: vendored LiteLLM extract refused ({exc})")]
    if inventory_doc is None:
        from agentflow_free import inventory
        inventory_doc = inventory.load(state_dir)
    if not inventory_doc:
        return [(True, f"{PREFIX} context: no free inventory snapshot to check")]
    res = litellm_context.compare(inventory_doc, data, cfg["context_tolerance_pct"])
    rows = [(True, f"{PREFIX} context: {res['checked']} free model(s), {res['matched']} in "
                   f"LiteLLM {data.get('tag')}, {res['agree']} agree within "
                   f"{cfg['context_tolerance_pct']:g}%")]
    if res["unknown"]:
        rows.append((False, f"{PREFIX} context: {len(res['unknown'])} with no context "
                            f"(counted as fits): {_ids(res['unknown'])}"))
    if res["disagree"]:
        rows.append((False, f"{PREFIX} context: {len(res['disagree'])} differ from LiteLLM "
                            f"by more than {cfg['context_tolerance_pct']:g}%: "
                            f"{_ids(res['disagree'])}"))
    return rows


# ---- doctor -----------------------------------------------------------------------------

def _ledger_entries(settings) -> list[dict]:
    from agentflow_loop import usage_ledger_io
    state_dir = Path(getattr(settings, "state_dir", "."))
    return usage_ledger_io._read_jsonl(Path(getattr(settings, "ledger_file",
                                                    state_dir / "ledger.jsonl")))


def doctor_checks(settings, *, now=None, runner=None, which=None,
                  pulse: bool = False) -> list[tuple[bool, str]]:
    """The `ledger check:` rows; [] when `[ledger_check] enabled` is off. Each part
    degrades to one info row when its source is absent; a part that raises becomes an
    info row too, so the doctor never fails on a cross-check."""
    cfg = config(settings)
    if not cfg["enabled"]:
        return []
    state_dir = getattr(settings, "state_dir", None)
    if state_dir is None:
        return [(True, f"{PREFIX} no state_dir configured")]
    parts = (("ccusage", lambda: ccusage_rows(cfg, state_dir, now=now, runner=runner,
                                              which=which, pulse=pulse)),
             ("otel", lambda: otel.doctor_rows(cfg, _ledger_entries(settings),
                                               cfg["tolerance_pct"])),
             ("context", lambda: context_rows(cfg, state_dir)))
    out: list[tuple[bool, str]] = []
    for name, fn in parts:
        try:
            out += fn()
        except Exception as exc:                                         # noqa: BLE001
            out.append((True, f"{PREFIX} {name}: unreadable ({exc})"))
    return out


# ---- measure (read-only, prints the full tables) ----------------------------------------

def _measure(args) -> int:
    cfg = dict(DEFAULTS) | {"enabled": True, "days": args.days, "ccusage_cli": args.ccusage or "",
                            "otel_jsonl": args.otel or ""}
    state_dir = Path(args.state_dir)
    print(f"# ledger cross-check, state_dir {state_dir}")
    if cfg["ccusage_cli"] and is_launcher(cfg["ccusage_cli"]):
        print(f"ccusage: refused {cfg['ccusage_cli']!r} (a package runner downloads code)")
    elif cfg["ccusage_cli"] and shutil.which(cfg["ccusage_cli"]):
        days = window(cfg["days"])
        rc, out, err = _run(ccusage_argv(shutil.which(cfg["ccusage_cli"]), days[0], days[-1]),
                            cfg["timeout_s"])
        if rc == 0:
            from agentflow_loop import usage_ledger_io
            res = compare_days(ledger_days(usage_ledger_io.read_rows(state_dir), days),
                               parse_ccusage(out), cfg["tolerance_pct"])
            print("\n| day | field | ledger | ccusage | diff % |\n|---|---|---|---|---|")
            for r in res:
                for f, (a, b) in r["pairs"].items():
                    print(f"| {r['day']} | {f} | {a:,} | {b:,} | {r['pcts'][f]:g} |")
                print(f"| {r['day']} | cost (not compared) | ${r['ledger_cost']:.2f} | "
                      f"${r['ccusage_cost']:.2f} | |")
        else:
            print(f"ccusage: exit {rc}: {(err or out).strip()[:300]}")
    else:
        print("ccusage: not installed or not named (--ccusage)")
    for ok, text in otel.doctor_rows(cfg, _ledger_entries(argparse.Namespace(
            state_dir=state_dir)), cfg["tolerance_pct"]):
        print(("" if ok else "WARN ") + text)
    from agentflow_free import inventory, litellm_context
    doc, data = inventory.load(state_dir), litellm_context.load()
    if doc:
        res = litellm_context.compare(doc, data, cfg["context_tolerance_pct"])
        print(f"\ncontext: {res['checked']} free models, {res['matched']} in LiteLLM "
              f"{data['tag']}, {len(res['unknown'])} unknown, {len(res['disagree'])} disagree")
        for p, m, theirs in res["unknown"]:
            print(f"  unknown  {p}:{m} (LiteLLM {theirs if theirs else '-'})")
        for p, m, ours, theirs, pct in res["disagree"]:
            print(f"  differs  {p}:{m} inventory {ours:,} vs LiteLLM {theirs:,} ({pct:g}%)")
    else:
        print("context: no free inventory snapshot")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="agentflow_loop.ledger_crosscheck")
    sub = parser.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("measure", help="print the cross-check tables, read-only")
    m.add_argument("--state-dir", required=True)
    m.add_argument("--days", type=int, default=DEFAULTS["days"])
    m.add_argument("--ccusage", default="", help="ccusage binary (never fetched)")
    m.add_argument("--otel", default="", help="OTLP JSON capture, one body per line")
    args = parser.parse_args(argv)
    return _measure(args)


if __name__ == "__main__":
    sys.exit(main())
