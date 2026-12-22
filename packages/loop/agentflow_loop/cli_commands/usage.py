"""`agentflow usage`: the shared usage ledger - every agent's token use and cost, per
agent, model, lane and job, across every install, plus the work moments and credit
readings it lines up against (docs/USAGE_LEDGER.md)."""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

NAME = "usage"

_SPANS = {"1h": timedelta(hours=1), "24h": timedelta(hours=24), "7d": timedelta(days=7),
          "30d": timedelta(days=30)}


def add_parser(sub) -> None:
    p = sub.add_parser("usage", help="the shared usage ledger: tokens and cost per agent, "
                                     "model, lane and job across every install "
                                     "(docs/USAGE_LEDGER.md)")
    p.add_argument("action", choices=["collect", "record", "moment", "credit", "rollup",
                                      "reconcile", "publish", "tiers"],
                   help="collect: this install's stores into the ledger | record [FILE]: "
                        "append JSONL rows from FILE or stdin | moment: note a work moment "
                        "| credit [CSV]: import credit readings, or --left to add one | "
                        "rollup: totals by --by | reconcile: credit windows against rows "
                        "and moments | publish: push this ledger to refs/heads/usage/<install> "
                        "| tiers: weekly steps and dollars by step tier and the share that "
                        "reached Claude or Devin (docs/STEP_TIERS.md)")
    p.add_argument("file", nargs="?", default=None)
    p.add_argument("--state-dir", default=None,
                   help="use this state dir instead of agentflow.toml's (cloud sessions)")
    p.add_argument("--install", default=None, help="install name when --state-dir is used")
    p.add_argument("--repo", default=None, help="git checkout for publish / --all-installs")
    p.add_argument("--remote", default="origin")
    p.add_argument("--no-push", action="store_true", help="publish: commit the ref only")
    p.add_argument("--all-installs", action="store_true",
                   help="rollup/reconcile/tiers: include every published install's ledger")
    p.add_argument("--by", default="agent",
                   help="rollup: comma list of agent, agent_kind, install, provider, "
                        "model, lane, job, day, source, cost_basis, tier, root")
    p.add_argument("--since", default=None, help="1h | 24h | 7d | 30d | an ISO time "
                   "(tiers: default the start of the ISO week three weeks back)")
    p.add_argument("--json", action="store_true")
    # moment / credit fields
    p.add_argument("--kind", default=None)
    p.add_argument("--actor", default="")
    p.add_argument("--lane", default="")
    p.add_argument("--job", default="")
    p.add_argument("--ref", default="")
    p.add_argument("--note", default="")
    p.add_argument("--value", default=None)
    p.add_argument("--left", default=None, help="credit: the balance left, in dollars")
    p.add_argument("--ts", default=None, help="ISO time (default now)")
    p.add_argument("--tz", default="America/New_York",
                   help="credit CSV: time zone of its timestamps (daylight saving handled)")
    p.add_argument("--utc-offset", type=float, default=None,
                   help="credit CSV: a fixed hours-from-UTC instead of --tz")


def _settings(args):
    if args.state_dir:
        return SimpleNamespace(state_dir=Path(args.state_dir),
                               name=args.install or "cloud", secrets_file=None,
                               dispatch_logs=Path(args.state_dir) / "dispatch_logs")
    from ._shared import load_settings
    return load_settings()


def _repo(args):
    if args.repo:
        return Path(args.repo)
    from agentflow_loop.config import REPO_ROOT
    return REPO_ROOT


def _since(text):
    if not text:
        return None
    if text in _SPANS:
        return datetime.now(timezone.utc) - _SPANS[text]
    from agentflow_budget import usage_ledger as ul
    dt = ul.parse_ts(text)
    if dt is None:
        raise ValueError(f"--since {text!r}: use 1h, 24h, 7d, 30d or an ISO time")
    return dt


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _print(obj, as_json: bool, text: str) -> None:
    print(json.dumps(obj, indent=1, default=str) if as_json else text)


def dispatch(args) -> int:
    from agentflow_budget import usage_ledger as ul
    from agentflow_loop import usage_ledger_io as io
    settings = _settings(args)
    if settings is None:
        return 2
    state_dir = settings.state_dir
    install = args.install or str(getattr(settings, "name", "") or "")
    secrets_file = getattr(settings, "secrets_file", None)

    if args.action == "collect":
        out = io.collect(settings)
        _print(out, args.json, f"collected {out['rows_appended']} rows, "
               f"{out['moments_appended']} moments from {out['sources']}"
               + (f"; errors: {out['errors']}" if out["errors"] else ""))
        return 1 if out["errors"] else 0

    if args.action == "record":
        try:
            text = Path(args.file).read_text(encoding="utf-8") if args.file \
                else sys.stdin.read()
        except OSError as exc:
            print(f"cannot read {args.file}: {exc}", file=sys.stderr)
            return 2
        rows = []
        for line in text.splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
        out = io.record(state_dir, rows, secrets_file, install=install)
        _print(out, args.json, f"appended {out['appended']}, unchanged {out['unchanged']}, "
               f"refused {out['refused']}")
        # a row with no id or time (a session with no data yet) is skipped, not fatal;
        # only a file where nothing at all was usable fails.
        if out["failed"]:
            return 1
        return 1 if out["refused"] and not (out["appended"] or out["unchanged"]) else 0

    if args.action == "moment":
        if not args.kind:
            print("usage: agentflow usage moment --kind <kind> [--lane --job --ref "
                  "--note --actor --value --ts]", file=sys.stderr)
            return 2
        out = io.record_moments(state_dir, [{
            "ts": args.ts or _now_iso(), "kind": args.kind, "actor": args.actor,
            "lane": args.lane, "job": args.job, "ref": args.ref, "note": args.note,
            "value": args.value}], secrets_file, install=install)
        _print(out, args.json, f"moment: appended {out['appended']}")
        return 0 if out["appended"] or out["unchanged"] else 1

    if args.action == "credit":
        if args.left is not None:
            try:
                left = float(args.left)
            except ValueError:
                print(f"--left {args.left!r} is not a dollar amount", file=sys.stderr)
                return 2
            moments = [{"ts": args.ts or _now_iso(), "kind": "credit_reading",
                        "actor": args.actor, "value": left,
                        "ref": args.ref or "claude-duet-credit", "note": args.note}]
        elif args.file:
            try:
                text = Path(args.file).read_text(encoding="utf-8")
            except OSError as exc:
                print(f"cannot read {args.file}: {exc}", file=sys.stderr)
                return 2
            try:
                moments = ul.credit_csv_moments(text, install=install or "duet-cloud",
                                                actor=args.actor,
                                                utc_offset_hours=args.utc_offset,
                                                tz_name=args.tz)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
        else:
            print("usage: agentflow usage credit <credit-log.csv> | --left <dollars>",
                  file=sys.stderr)
            return 2
        out = io.record_moments(state_dir, moments, secrets_file, install=install)
        _print(out, args.json, f"credit readings: appended {out['appended']}, "
               f"already there {out['unchanged']}")
        return 1 if out["failed"] else 0

    if args.action == "tiers":
        from agentflow_budget import step_tiers
        repo = _repo(args) if args.all_installs else None
        rows, moments = io.load_all(state_dir, repo, args.remote if args.all_installs
                                    else None)
        try:
            # default: whole ISO weeks, this one and the three before it
            since = _since(args.since) if args.since else \
                step_tiers.week_start(datetime.now(timezone.utc), weeks_back=3)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        weeks = step_tiers.tier_report(rows, moments, since=since)
        _print(weeks, args.json, step_tiers.tier_report_text(weeks))
        return 0

    if args.action in ("rollup", "reconcile"):
        repo = _repo(args) if args.all_installs else None
        rows, moments = io.load_all(state_dir, repo, args.remote if args.all_installs
                                    else None)
        if args.action == "rollup":
            by = tuple(k.strip() for k in args.by.split(",") if k.strip())
            try:
                groups = ul.rollup(rows, by=by, since=_since(args.since))
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            _print(groups, args.json, ul.rollup_text(groups, by))
            return 0
        windows = ul.reconcile(moments, rows, moments)
        if args.json:
            print(json.dumps(windows, indent=1))
            return 0
        if not windows:
            print("fewer than two credit readings in the ledger")
            return 0
        for w in windows:
            if w.get("used_usd") is None:
                print(f"{w['from']} -> {w['to']}: {w['note']}")
                continue
            kinds = {}
            for m in w["moments"]:
                kinds[m["kind"]] = kinds.get(m["kind"], 0) + 1
            print(f"{w['from']} -> {w['to']}: ${w['used_usd']:.2f} in {w['hours']:.2f} h "
                  f"(${w['usd_per_hour'] or 0:.2f}/h); ledger rows ${w['ledger_usd']:.2f}; "
                  f"moments {kinds or 'none'}")
        return 0

    if args.action == "publish":
        out = io.publish(state_dir, install, _repo(args),
                         None if args.no_push else args.remote)
        _print(out, args.json, json.dumps(out))
        return 0 if out.get("ok") else 1
    return 2
