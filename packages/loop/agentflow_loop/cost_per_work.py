"""`agentflow cost-per-work`: dollars spent per unit of work, between spend readings
(docs/plans/2026-12-06-agent-test-burn.md section 5).

Spend comes from a readings CSV: one row per reading of a budget meter (Claude Duet
credit, a provider balance), `timestamp_et,left_usd,...` as Robert pastes them.
Work comes from records the swarm already writes - nobody logs anything extra:

- the shared verify ledger (`verify/requests.jsonl` on the relay): suite runs;
- relay mail (`relay/*.jsonl` on the same branch, de-duplicated by mid): mail by
  kind and by the type of its `agentflow/1` block (docs/MAIL_FORMATS.md);
- GitHub (`gh api`, optional): PRs merged and opened, and those from `claude/` heads.

Every agent "logs" work by doing it the normal way: mailing a `verify_result` or
`delivered` block, filing a verify request, merging a PR. Each consecutive pair of readings is one
window; `--out FILE` appends one CSV row per window so the before/after of a cost
change can be read back. Counts are activity, not value - the line says so.

Stdlib only (plus the `gh` CLI for the GitHub counts).
"""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta, tzinfo
from itertools import pairwise
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console window on Windows



class _USEastern(tzinfo):
    """US Eastern by the post-2007 rule, for a Python with no tz database (a
    Windows venv without tzdata): DST from 2 AM on March's 2nd Sunday to 2 AM on
    November's 1st Sunday, local time, honouring `fold` as zoneinfo does."""

    @staticmethod
    def _sunday(year: int, month: int, nth: int) -> datetime:
        first = datetime(year, month, 1)  # noqa: DTZ001 - local wall clock on purpose
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))

    def dst(self, dt):
        if dt is None:
            return timedelta(0)
        naive = dt.replace(tzinfo=None, fold=0)
        start = self._sunday(naive.year, 3, 2).replace(hour=2)
        end = self._sunday(naive.year, 11, 1).replace(hour=2)
        hour = timedelta(hours=1)
        if start <= naive < start + hour:  # the skipped hour: fold 0 reads as EST (PEP 495)
            return hour if dt.fold else timedelta(0)
        if end - hour <= naive < end:  # the repeated hour: fold 0 is the first pass, EDT
            return timedelta(0) if dt.fold else hour
        return hour if start <= naive < end else timedelta(0)

    def utcoffset(self, dt):
        return timedelta(hours=-5) + self.dst(dt)

    def tzname(self, dt):
        return "EDT" if self.dst(dt) else "EST"


def _eastern() -> tzinfo:
    try:
        return ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        return _USEastern()


ET = _eastern()
RELAY = "claude/mailbox-relay"
LEDGER = "verify/requests.jsonl"
SUITE_OUTCOMES = ("safe", "not_safe", "inconclusive")
SUITE_TIERS = ("full", "feature", "patch", "targeted", "test-only")
FIELDS = ("start_utc", "end_utc", "minutes", "spent_usd", "usd_per_hour", "suite_runs",
          "mail", "verdict_mail", "delivered_mail", "prs_merged", "prs_opened",
          "claude_prs_merged", "usd_per_merged_pr", "usd_per_verdict", "usd_per_suite_run",
          "agent")


def _utc(value: str, tz=ET) -> datetime | None:
    """A reading's timestamp (local `YYYY-MM-DD HH:MM`, or ISO with offset) in UTC."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(UTC)


def readings(path: str) -> list[tuple[datetime, float]]:
    """(utc time, dollars left) per row, oldest first; malformed rows skipped."""
    out = []
    with open(path, encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            at = _utc(row.get("timestamp_et") or row.get("timestamp") or "")
            try:
                left = float(row.get("left_usd") or "")
            except ValueError:
                continue
            if at is not None:
                out.append((at, left))
    out.sort()
    return out


def windows(reads) -> list[tuple[datetime, datetime, float]]:
    """(start, end, spent) per consecutive pair where money went down (a reset,
    where `left` rises, starts a fresh window and is skipped)."""
    out = []
    for (t0, l0), (t1, l1) in pairwise(reads):
        if t1 > t0 and l1 <= l0:
            out.append((t0, t1, round(l0 - l1, 2)))
    return out


def _in(at, start: datetime, end: datetime) -> bool:
    t = _utc(str(at or ""), UTC)
    return t is not None and start <= t < end


def _parse_jsonl(text: str) -> list[dict]:
    out = []
    for line in (text or "").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def relay_records(repo_dir: str, remote: str = "origin", branch: str = RELAY,
                  fetch: bool = True, warn: list | None = None) -> tuple[list[dict], list[dict]]:
    """(ledger records, de-duplicated mail records) from the relay tip. A source
    that cannot be read adds a line to `warn`, so a 0 is never mistaken for none."""
    warn = [] if warn is None else warn
    def git(*args):
        return subprocess.run(["git", "-C", repo_dir, *args], capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              check=False, creationflags=_NO_WINDOW)
    if fetch and git("fetch", "-q", remote, branch).returncode != 0:
        warn.append(f"could not fetch {remote} {branch}: reading the local copy")
    ref = f"{remote}/{branch}"
    shown = git("show", f"{ref}:{LEDGER}")
    if shown.returncode != 0:
        warn.append(f"could not read {LEDGER} on {ref}: suite runs count as 0")
    ledger = _parse_jsonl(shown.stdout)
    tree = git("ls-tree", "--name-only", f"{ref}", "relay/")
    if tree.returncode != 0:
        warn.append(f"could not list relay/ on {ref}: mail counts as 0")
    names = [n for n in tree.stdout.split() if n.endswith(".jsonl")]
    mail, seen = [], set()
    for name in names:
        for rec in _parse_jsonl(git("show", f"{ref}:{name}").stdout):
            key = rec.get("mid") or (rec.get("from"), rec.get("at"), rec.get("text"))
            if key in seen or not rec.get("to"):
                continue
            seen.add(key)
            mail.append(rec)
    return ledger, mail


def github_prs(repos, start: datetime, end: datetime, runner=None,
               warn: list | None = None) -> dict:
    """PRs merged and opened in the window across `repos` (owner/name), via gh.
    A repo gh cannot read adds a line to `warn`."""
    warn = [] if warn is None else warn
    run = runner or (lambda args: subprocess.run(args, capture_output=True, text=True,
                                                  encoding="utf-8", errors="replace",
                                                  check=False,
                                                  creationflags=_NO_WINDOW).stdout)
    merged = opened = claude_merged = 0
    for repo in repos:
        for page in range(1, 6):
            url = (f"repos/{repo}/pulls?state=all&sort=updated"
                   f"&direction=desc&per_page=100&page={page}")
            text = run(["gh", "api", url])
            try:
                prs = json.loads(text) if text else None
            except ValueError:
                prs = None
            if not isinstance(prs, list):
                warn.append(f"could not read PRs of {repo} (gh api): its PRs count as 0")
                break
            if not prs:
                break
            for pr in prs:
                if _in(pr.get("merged_at"), start, end):
                    merged += 1
                    if str((pr.get("head") or {}).get("ref", "")).startswith("claude/"):
                        claude_merged += 1
                if _in(pr.get("created_at"), start, end):
                    opened += 1
            oldest = _utc(str(prs[-1].get("updated_at") or ""), UTC)
            if oldest is not None and oldest < start:
                break
    return {"prs_merged": merged, "prs_opened": opened, "claude_prs_merged": claude_merged}


def count(ledger, mail, start: datetime, end: datetime, agents=()) -> dict:
    """Work in [start, end): suite runs from the ledger, mail by kind and block type.
    `agents` limits mail and suite runs to those senders/installs when given."""
    agents = {a.lower() for a in agents}
    suites = 0
    for rec in ledger:
        if rec.get("type") != "result" or not _in(rec.get("at"), start, end):
            continue
        if rec.get("outcome") not in SUITE_OUTCOMES:
            continue
        if str(rec.get("effective_tier") or rec.get("tier") or "full") not in SUITE_TIERS:
            continue
        if agents and str(rec.get("install", "")).lower() not in agents:
            continue
        suites += 1
    from agentflow_loop import mail_block
    kinds, types = Counter(), Counter()
    n = verdicts = 0
    for rec in mail:
        if not _in(rec.get("at"), start, end):
            continue
        if agents and str(rec.get("from", "")).lower() not in agents:
            continue
        n += 1
        kinds[str(rec.get("kind"))] += 1
        block = mail_block.parse(rec.get("text"))
        kind = block.type if block else ""
        if kind:
            types[kind] += 1
        if rec.get("kind") == "verdict" or kind == "verify_result":
            verdicts += 1                       # either marker, counted once
    return {"suite_runs": suites, "mail": n, "verdict_mail": verdicts,
            "delivered_mail": types["delivered"], "kinds": dict(kinds),
            "types": dict(types)}


def _per(spent: float, n: int) -> str:
    return f"{spent / n:.2f}" if n else ""


def row_for(start, end, spent, work: dict, agent: str = "") -> dict:
    minutes = round((end - start).total_seconds() / 60)
    return {"start_utc": start.isoformat(timespec="minutes"),
            "end_utc": end.isoformat(timespec="minutes"), "minutes": minutes,
            "spent_usd": f"{spent:.2f}",
            "usd_per_hour": f"{spent / (minutes / 60):.2f}" if minutes else "",
            "suite_runs": work.get("suite_runs", 0), "mail": work.get("mail", 0),
            "verdict_mail": work.get("verdict_mail", 0),
            "delivered_mail": work.get("delivered_mail", 0),
            "prs_merged": work.get("prs_merged", ""), "prs_opened": work.get("prs_opened", ""),
            "claude_prs_merged": work.get("claude_prs_merged", ""),
            "usd_per_merged_pr": _per(spent, int(work.get("prs_merged") or 0)),
            "usd_per_verdict": _per(spent, int(work.get("verdict_mail") or 0)),
            "usd_per_suite_run": _per(spent, int(work.get("suite_runs") or 0)),
            "agent": agent}


def line_for(row: dict) -> str:
    start = row["start_utc"][11:16]
    end = row["end_utc"][11:16]
    parts = [(f"COST {row['start_utc'][:10]} {start}-{end}Z {row['minutes']}m "
              f"${row['spent_usd']} (${row['usd_per_hour']}/h)"),
             (f"suites={row['suite_runs']} mail={row['mail']} "
              f"verdicts={row['verdict_mail']} delivered={row['delivered_mail']}")]
    if row["prs_merged"] != "":
        parts.append(f"merged={row['prs_merged']} (claude/ {row['claude_prs_merged']}) "
                     f"opened={row['prs_opened']}")
    per = [f"{k}=${row[f'usd_per_{k}']}" for k in ("merged_pr", "verdict", "suite_run")
           if row[f"usd_per_{k}"]]
    if per:
        parts.append("per " + " ".join(per))
    return " | ".join(parts)


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("readings", help="spend readings CSV (timestamp_et,left_usd,...)")
    p.add_argument("--agent", action="append", default=[],
                   help="count only mail from / suite runs by this name (repeatable); "
                        "default: everyone")
    p.add_argument("--github", action="append", default=[], metavar="OWNER/REPO",
                   help="also count PRs merged/opened in this repo (repeatable; needs gh)")
    p.add_argument("--last", type=int, default=0, help="only the newest N windows")
    p.add_argument("--out", default=None, help="append one CSV row per window here")
    p.add_argument("--relay-repo", default=".", help="checkout to read the relay from")
    p.add_argument("--no-fetch", action="store_true")


def run(args, *, relay=None, gh_runner=None) -> int:
    try:
        wins = windows(readings(args.readings))
    except OSError as exc:
        print(f"ERROR cost-per-work: {exc}")
        return 1
    if args.last:
        wins = wins[-args.last:]
    if not wins:
        print("COST no window: need two readings where the amount left went down")
        return 2
    warn: list = []
    ledger, mail = relay if relay is not None else relay_records(
        args.relay_repo, fetch=not args.no_fetch, warn=warn)
    rows = []
    for start, end, spent in wins:
        work = count(ledger, mail, start, end, args.agent)
        if args.github:
            work.update(github_prs(args.github, start, end, gh_runner, warn))
        rows.append(row_for(start, end, spent, work, ",".join(args.agent)))
    for row in rows:
        print(line_for(row))
    for line in dict.fromkeys(warn):
        print(f"WARN {line}")
    print("note: counts are activity, not value; one window's spend covers every "
          "session on that meter")
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(args.out, encoding="utf-8") as fh:
                new = not fh.read(1)
        except OSError:
            new = True
        with open(args.out, "a", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=FIELDS)
            if new:
                w.writeheader()
            w.writerows(rows)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="cost_per_work", description=__doc__.splitlines()[0])
    add_arguments(p)
    return run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
