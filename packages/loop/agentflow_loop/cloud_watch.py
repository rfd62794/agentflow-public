"""`agentflow cloud-watch`: one beat of the laptop's watch over claude-cloud.

docs/directives/Cloud_Watcher_Directive.md (Robert, 2026-09-24: "You need a dedicated watcher
to keep helping Cloud Claude along whenever possible"). claude-cloud builds from a Linux clone
and cannot run the Windows half of the suite, so its PRs waited on someone noticing them, and
twice today it dropped off the tailnet with nobody noticing. One beat, five lanes, in order:

  verify    open cloud PRs (head `claude/*`, or an `assignee: claude-cloud*` body line): run
            `agentflow verify` on ONE new head per beat (8-12 min each), record it, comment the
            result once. Drafts are verified too, never merged.
  merge     a non-draft cloud PR whose current head verified safe here, touching nothing on the
            hold list, merges with --match-head-commit (a push after the verify voids it).
            Everything else is listed for Robert with the reason - never merged silently.
            Skipped entirely when the peer spec carries `merge = false` - a review-only
            install (the Tower's cloud Claude) then verifies and comments but never merges.
  liveness  the cloud peer missing from `tailscale status` two beats running: one brief line
            per outage. Its mail rides the git relay (docs/MAILBOX.md), so nobody is asked
            for a Tailscale key - Robert mints none. With `[tailnet] mint_for` naming it,
            one key per outage is minted from the sealed OAuth client and mailed sealed.
  inbox     new notes on origin/main written **For:** this install, and cloud mail to it,
            summarised into the brief; a question is marked as one.
  answer    a cloud note or message naming a PR this install verified gets the result back -
            on the mailbox when the hub answers, else as a PR comment.

Idempotent through `<state_dir>/cloud_watch.jsonl` (append-only facts: verified, verify_attempt,
commented, merged, listed, noted, told, answered) plus `cloud_watch.json` (the notes snapshot,
the mail cursor, the miss streak). `--dry-run` and `--why` read but never write, run a verify,
comment, merge, post a note, send mail or notify. One beat at a time: a lock file makes a second
one a no-op, because the pulse spawns it detached and a verify outlives a minute.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import (cloud_watch_tier, merge_builder, merge_hold_clear,
                            merge_peer_evidence, merge_ready, merge_review, producer_ledger,
                            verify_failure_evidence)
from directive_queue_mcp import mailbox_client, runner

CLOUD = "claude-cloud"
LOG = "cloud_watch.jsonl"
STATE = "cloud_watch.json"
LOCK = "cloud_watch.lock"
LOCK_STALE_S = 45 * 60          # a verify is 8-12 min; a lock this old is a dead beat's
MISSES_FOR_OUTAGE = 2
RELAY_BRANCH = "claude/mailbox-relay"
VERIFY_TIMEOUT_RETRY_CAP = 2
VERIFY_RETRY_COOLDOWN = timedelta(hours=6)   # transient kinds retry once per window
# not a verdict on the diff (a busy machine, a crashed runner): capped, but never for good
VERIFY_COOLDOWN_KINDS = ("error", "queue_timeout", "resource_kill")
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# Robert's merge rule for cloud PRs, on top of merge_ready.HOLD_PATHS (which still applies).
CLOUD_HOLD_PATHS = (
    ("web static files", ("*web/static/*",)),
    ("an image", ("*.png", "*.svg")),
    ("permission or allow-list rules", ("*devin_rules.json",)),
)
CLOUD_HOLD_TEXT = (("the Devin allow-list (DEVIN_ALLOW_RULES)", "DEVIN_ALLOW_RULES"),)

# Any claude-cloud* actor: the laptop's claude-cloud and the Tower's own claude-cloud
# actor (a distinct install, e.g. claude-cloud-tower) both count as cloud PRs.
_ASSIGNEE_RE = re.compile(r"^\s*assignee:\s*claude-cloud[\w-]*\s*$",
                          re.IGNORECASE | re.MULTILINE)
_PR_REF_RE = re.compile(r"(?<![\w/])#(\d{1,6})\b")
_FOR_RE = re.compile(r"\*\*For:\*\*([^\n]*)", re.IGNORECASE)


# ---- state ----------------------------------------------------------------------------------

@dataclass
class Facts:
    """What cloud_watch.jsonl says already happened - the idempotency record."""
    verified: dict = field(default_factory=dict)      # sha -> the verify record
    verify_attempts: dict = field(default_factory=dict)  # (repo, sha) -> the latest attempt
    verify_attempt_counts: dict = field(default_factory=dict)  # (repo, sha, kind) -> attempts
    commented: set = field(default_factory=set)       # sha
    merged: set = field(default_factory=set)          # pr number
    listed: set = field(default_factory=set)          # (pr, sha, reason)
    noted: set = field(default_factory=set)           # date of an outage note
    told: set = field(default_factory=set)            # outage id noted in the brief
    minted: set = field(default_factory=set)          # outage id a tailnet key was minted for
    answered: set = field(default_factory=set)        # (pr, sha); old facts stay (source, pr)


def load_facts(state_dir: Path) -> Facts:
    facts = Facts()
    try:
        lines = (Path(state_dir) / LOG).read_text(encoding="utf-8").splitlines()
    except OSError:
        return facts
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        kind = rec.get("kind") if isinstance(rec, dict) else None
        if isinstance(rec, dict) and rec.get("fact") == "verify_attempt" \
                and rec.get("repo") and rec.get("sha"):
            facts.verify_attempts[(rec["repo"], rec["sha"])] = rec
            try:
                attempts = int(rec.get("attempts") or 0)
            except (TypeError, ValueError):
                attempts = 0
            count_key = (rec["repo"], rec["sha"], rec.get("kind"))
            facts.verify_attempt_counts[count_key] = max(
                attempts, facts.verify_attempt_counts.get(count_key, 0))
        elif kind == "verified" and rec.get("sha"):
            facts.verified[rec["sha"]] = rec
        elif kind == "commented":
            facts.commented.add(rec.get("sha"))
        elif kind == "merged":
            facts.merged.add(rec.get("pr"))
        elif kind == "listed":
            facts.listed.add((rec.get("pr"), rec.get("sha"), rec.get("reason")))
        elif kind == "noted":
            facts.noted.add(rec.get("date"))
        elif kind == "told":
            facts.told.add(rec.get("outage"))
        elif kind == "minted":
            facts.minted.add(rec.get("outage"))
        elif kind == "answered":
            key = (rec.get("pr"), rec.get("sha")) if rec.get("sha") \
                else (rec.get("source"), rec.get("pr"))   # pre-topic facts
            facts.answered.add(key)
    return facts


def _append(state_dir: Path, rec: dict) -> None:
    path = Path(state_dir) / LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(rec, sort_keys=True) + "\n")


def load_state(state_dir: Path) -> dict:
    try:
        data = json.loads((Path(state_dir) / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def save_state(state_dir: Path, data: dict) -> None:
    path = Path(state_dir) / STATE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")


def take_lock(state_dir: Path, now: float) -> bool:
    path = Path(state_dir) / LOCK
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if now - path.stat().st_mtime > LOCK_STALE_S:
            path.unlink()
    except OSError:
        pass
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as handle:
        handle.write(str(os.getpid()))
    return True


def drop_lock(state_dir: Path) -> None:
    try:
        (Path(state_dir) / LOCK).unlink()
    except OSError:
        pass


# ---- pure rules -----------------------------------------------------------------------------

def is_cloud_pr(pr: dict) -> bool:
    return (str(pr.get("headRefName") or "").startswith("claude/")
            or bool(_ASSIGNEE_RE.search(pr.get("body") or "")))


def cloud_hold(files: list[str], diff: str) -> str | None:
    """Why a verified cloud PR still waits for Robert, or None when the rule lets it merge."""
    reason = merge_ready.hold_reason(files)
    if reason:
        return reason
    for label, patterns in CLOUD_HOLD_PATHS:
        hit = [f for f in files if any(fnmatch.fnmatch(f, p) for p in patterns)]
        if hit:
            return f"touches {label}: {', '.join(sorted(hit)[:4])}"
    for label, needle in CLOUD_HOLD_TEXT:
        if needle in (diff or ""):
            return f"changes {label}"
    return None


def written_for_local(text: str, tags: set) -> bool:
    """A note whose **For:** line (in its first few lines) names this install."""
    head = "\n".join(text.splitlines()[:8])
    return any(t in m.group(1).lower() for m in _FOR_RE.finditer(head) for t in tags)


def written_by_cloud(text: str) -> bool:
    head = "\n".join(text.splitlines()[:8]).lower()
    return "**from:** claude-cloud" in head or "**from:** cloud" in head


def questions(text: str) -> list[str]:
    return [ln.strip(" -*") for ln in text.splitlines() if ln.strip().endswith("?")][:3]


def pr_refs(text: str) -> list[int]:
    return sorted({int(n) for n in _PR_REF_RE.findall(text or "")})


def cloud_peer(settings) -> dict | None:
    """`[collective] cloud_peer`, else the `[collective] peers` entry whose install is
    claude-cloud or claude-cloud-<x> (the Tower's claude-cloud-tower). The exact
    claude-cloud wins; otherwise the first matching entry, in file order."""
    coll = getattr(settings, "collective", None) or {}
    if isinstance(coll.get("cloud_peer"), dict):
        return coll["cloud_peer"]
    found = [spec for spec in coll.get("peers") or []
             if isinstance(spec, dict) and isinstance(spec.get("install"), str)
             and (spec["install"] == CLOUD or spec["install"].startswith(CLOUD + "-"))]
    return next((s for s in found if s["install"] == CLOUD), found[0] if found else None)


def merge_enabled(peer) -> bool:
    """May cloud-watch merge this peer's PRs? Fails closed: a peer with no `merge` key (or
    no peer at all) keeps the old default, merging; a `merge` key merges only when it is
    exactly the boolean True - 'false', 'no', 0, None, a list all mean off."""
    return not peer or peer.get("merge", True) is True


def merge_problem(peer) -> str | None:
    """Why `merge` on this peer is not a boolean (named, never a secret), else None."""
    if not peer or "merge" not in peer or isinstance(peer["merge"], bool):
        return None
    v = peer["merge"]
    shown = repr(v)[:24] if v is None or isinstance(v, (str, int, float)) else type(v).__name__
    return f"merge = {shown} is not a boolean (use true or false)"


def _dq_env(settings) -> dict:
    return {"AGENTFLOW_CONFIG": str(getattr(settings, "source", "") or "")}


def local_box(settings) -> str:
    """The mailbox name this install reads and sends as: the queue's install-scoped
    robert-claude actor (robert-claude-laptop on the laptop, robert-claude-tower on the
    Tower). An unresolvable install falls back to the bare robert-claude, the same
    fail-closed rule config.human_actor documents."""
    from directive_queue_mcp import config as dq_config
    return dq_config.human_actor("robert-claude", env=_dq_env(settings))


def local_tags(settings) -> set:
    """The names a **For:** line may use to reach this install: its [install] name and
    its short suffix (personal-laptop -> laptop, tower-b -> tower). An unresolvable
    install answers to "laptop" - the laptop's own behaviour on a config-free settings
    object (tests, first boot)."""
    from directive_queue_mcp import config as dq_config
    from directive_queue_mcp.queue_block import INSTALL_SUFFIXES
    name = dq_config.install_name(_dq_env(settings))
    return {t for t in (str(name).lower(), INSTALL_SUFFIXES.get(name, "laptop")) if t}


def peer_online(status: dict, peer: dict) -> bool:
    """Is the cloud node in `tailscale status --json` and online? Matched by its tailnet IP
    (tailscale_ip, else fastpath_ip) or its hostname (default cloud-claude)."""
    ip = str(peer.get("tailscale_ip") or peer.get("fastpath_ip") or "")
    host = str(peer.get("hostname") or "cloud-claude").lower()
    for node in (status.get("Peer") or {}).values():
        if not isinstance(node, dict):
            continue
        if (ip and ip in (node.get("TailscaleIPs") or [])) or \
                str(node.get("HostName") or "").lower() == host:
            return bool(node.get("Online"))
    return False


def verify_failure_kind(rep) -> str | None:
    if getattr(rep, "timed_out", False):
        return "timeout"
    if getattr(rep, "queue_timeout", False):
        return "queue_timeout"
    if getattr(rep, "resource_kill", False):
        return "resource_kill"
    if getattr(rep, "verify_error", "") or getattr(rep, "no_declared_suite", False):
        return None                          # a returned verdict: recorded as verified
    reasons = list(getattr(rep, "reasons", []) or [])
    if any(str(r).startswith("runner crashed:") for r in reasons):
        return "error"
    if not getattr(rep, "safe", False) and not getattr(rep, "line", "") \
            and not reasons and not getattr(rep, "failures", []):
        return "error"
    return None


def process_started(pid: int) -> float | None:
    try:
        return runner._proc_started(pid)
    except Exception:                                            # noqa: BLE001
        return None


# ---- the beat -------------------------------------------------------------------------------

@dataclass
class Step:
    lane: str
    action: str             # what was (or, in a dry run, would be) done - "" for a skip
    why: str
    pr: int | None = None


class Beat:
    def __init__(self, settings, repo: Path, seams, *, dry_run: bool, now: datetime):
        self.settings, self.repo, self.seams = settings, Path(repo), seams
        self.dry, self.now = dry_run, now
        self.state_dir = Path(settings.state_dir)
        self.facts = load_facts(self.state_dir)
        self.state = load_state(self.state_dir)
        self.steps: list[Step] = []
        self.brief: list[str] = []
        self.slug = None
        self.peer = cloud_peer(settings) or {}
        self.peer_name = str(self.peer.get("install") or CLOUD)
        # merge = false on the peer spec: review-only watching (the Tower) - verify
        # and comment, never merge. Absent merges, so the laptop is unchanged; a
        # non-boolean value fails closed (merge_enabled).
        self.merges_on = merge_enabled(self.peer)
        self.tags = local_tags(settings)
        self.box = local_box(settings)

    def step(self, lane, action, why, pr=None):
        self.steps.append(Step(lane, action, why, pr))

    def record(self, rec: dict) -> None:
        if not self.dry:
            _append(self.state_dir, {**rec, "at": self.now.isoformat(timespec="seconds")})

    def _record_verify_attempt(self, repo: str, sha: str, kind: str,
                               branch: str = "", pr: int | None = None) -> dict:
        key = (repo, sha)
        count_key = (repo, sha, kind)
        attempts = self.facts.verify_attempt_counts.get(count_key, 0) + 1
        rec = {"fact": "verify_attempt", "kind": kind, "repo": repo, "sha": sha,
               "branch": branch, "pr": pr, "attempts": attempts,
               "at": self.now.isoformat(timespec="seconds")}
        self.record(rec)
        self.facts.verify_attempts[key] = rec
        self.facts.verify_attempt_counts[count_key] = attempts
        return rec

    def _write_verify_pending(self, repo: str, sha: str, branch: str, pr: int,
                              started: datetime) -> None:
        if self.dry:
            return
        pid = os.getpid()
        self.state["verify_pending"] = {
            "repo": repo, "sha": sha, "branch": branch, "pr": pr, "pid": pid,
            "proc_started": process_started(pid),
            "at": started.isoformat(timespec="seconds")}
        save_state(self.state_dir, self.state)

    def _clear_verify_pending(self) -> None:
        if not self.dry and self.state.pop("verify_pending", None) is not None:
            save_state(self.state_dir, self.state)

    def _pid_alive(self, pid, proc_started=None) -> bool:
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return False
        if pid <= 0:
            return False
        probe = getattr(self.seams, "pid_alive", None) or runner.pid_alive
        try:
            try:
                return bool(probe(pid, proc_started))
            except TypeError:
                return bool(probe(pid))
        except Exception:                                        # noqa: BLE001
            return True

    def _settle_verify_pending(self) -> dict | None:
        pending = self.state.get("verify_pending")
        if not isinstance(pending, dict):
            return None
        repo = str(pending.get("repo") or self.slug or "")
        sha = str(pending.get("sha") or "")
        branch = str(pending.get("branch") or "")
        pr = pending.get("pr")
        if not sha:
            self._clear_verify_pending()
            return None
        if sha in self.facts.verified:
            self._clear_verify_pending()
            return None
        if self._pid_alive(pending.get("pid"), pending.get("proc_started")):
            self.step("verify", "", f"verify for head {sha[:7]} is still running; "
                                    "not starting another", pr)
            return pending
        if self.dry:
            self.step("verify", "would record a killed verify attempt",
                      f"previous verify for head {sha[:7]} never returned", pr)
            return None
        self._clear_verify_pending()
        rec = self._record_verify_attempt(repo, sha, "killed", branch, pr)
        self.step("verify", "recorded killed attempt",
                  f"previous verify for head {sha[:7]} never returned "
                  f"(attempt {rec['attempts']})", pr)
        return None

    def _capped_verify_attempt(self, sha: str) -> dict | None:
        rec = self.facts.verify_attempts.get((self.slug, sha))
        if not rec or rec.get("kind") not in ("timeout", "killed", *VERIFY_COOLDOWN_KINDS):
            return None
        try:
            attempts = int(rec.get("attempts") or 0)
        except (TypeError, ValueError):
            attempts = 0
        if attempts < VERIFY_TIMEOUT_RETRY_CAP:
            return None
        if rec.get("kind") in VERIFY_COOLDOWN_KINDS:    # transient faults must not park a head
            try:
                if self.now - datetime.fromisoformat(rec["at"]) >= VERIFY_RETRY_COOLDOWN:
                    return None
            except (KeyError, TypeError, ValueError):
                return None
        return rec

    # -- verify + merge ------------------------------------------------------------------------

    def prs(self) -> list[dict] | None:
        listed = self.seams.gh("pr", "list", "--repo", self.slug, "--state", "open", "--json",
                               "number,title,headRefName,headRefOid,baseRefName,isDraft,body",
                               "--limit", str(merge_ready.PR_LIST_LIMIT))
        if listed is None:
            return None
        return sorted([p for p in json.loads(listed or "[]") if is_cloud_pr(p)],
                      key=lambda p: p["number"])

    def comment(self, n: int, body: str) -> bool:
        if self.dry:
            return True
        return self.seams.gh("pr", "comment", str(n), "--repo", self.slug, "--body", body) is not None

    def verify_lane(self, prs: list[dict]) -> None:
        if self._settle_verify_pending() is not None:
            return
        todo = []
        for p in prs:
            sha = p.get("headRefOid")
            if sha in self.facts.verified:
                self.step("verify", "", f"head {sha[:7]} already verified here", p["number"])
                continue
            capped = self._capped_verify_attempt(sha)
            if capped is not None:
                then = "not re-verified"
                if capped.get("kind") in VERIFY_COOLDOWN_KINDS:
                    then = f"retried after VERIFY_RETRY_COOLDOWN={VERIFY_RETRY_COOLDOWN}"
                self.step("verify", "", f"head {sha[:7]} capped after "
                                        f"{capped.get('attempts')} {capped.get('kind')} attempts "
                                        f"(VERIFY_TIMEOUT_RETRY_CAP={VERIFY_TIMEOUT_RETRY_CAP}); "
                                        f"{then}", p["number"])
                continue
            todo.append(p)
        if not todo:
            return
        pr, later = todo[0], todo[1:]
        for p in later:
            self.step("verify", "", "waiting its turn - one verify per beat", p["number"])
        n, branch, sha = pr["number"], pr["headRefName"], pr["headRefOid"]
        if self.dry:
            self.step("verify", f"would run agentflow verify {branch}", f"new head {sha[:7]}", n)
            return
        started = datetime.now(timezone.utc)
        self._write_verify_pending(self.slug, sha, branch, n, started)
        try:
            rep = self.seams.verify(branch, pr.get("baseRefName") or "main", sha)
        except Exception as exc:                                     # noqa: BLE001
            self._clear_verify_pending()
            rec = self._record_verify_attempt(self.slug, sha, "error", branch, n)
            self.step("verify", "verify error", f"head {sha[:7]} verify raised "
                                                f"{type(exc).__name__}; error attempt "
                                                f"{rec['attempts']}", n)
            return
        ended = datetime.now(timezone.utc)
        self._clear_verify_pending()
        if rep.head and rep.head != sha:
            self.step("verify", "", f"head moved during verify ({rep.head[:7]} vs {sha[:7]}); "
                                    "the next beat verifies the new head", n)
            return
        failure_kind = verify_failure_kind(rep)
        if failure_kind is not None:
            rec = self._record_verify_attempt(self.slug, sha, failure_kind, branch, n)
            self.step("verify", "verify incomplete", f"head {sha[:7]} recorded "
                                                     f"{failure_kind} attempt {rec['attempts']}; "
                                                     "no verdict", n)
            return
        rec = {"kind": "verified", "sha": sha, "pr": n, "branch": branch, "safe": bool(rep.safe),
               "line": rep.line, "tier": getattr(rep, "tier", None) or "full",
               **verify_failure_evidence.evidence_fields(rep),
               "reasons": rep.reasons[:5], "started": started.isoformat(timespec="seconds"),
               "ended": ended.isoformat(timespec="seconds")}
        self.record(rec)
        self.facts.verified[sha] = rec
        self.step("verify", "verified", rep.line or "; ".join(rep.reasons)[:200] or "not safe", n)
        self.brief.append(f"cloud PR #{n} verified: " + (rep.line or "NOT safe - "
                                                          + "; ".join(rep.reasons)[:200]))
        if sha not in self.facts.commented:
            body = (self.seams.render(rep) + "\n\n" + cloud_watch_tier.disclosure(rep)
                    + "\n\nPosted by `agentflow cloud-watch` "
                    "(the laptop's merged-tree verify, Windows).\n")
            if self.comment(n, body):
                self.record({"kind": "commented", "sha": sha, "pr": n})
                self.facts.commented.add(sha)

    def merge_lane(self, prs: list[dict]) -> None:
        for pr in prs:
            n, sha = pr["number"], pr["headRefOid"]
            rec = self.facts.verified.get(sha)
            if n in self.facts.merged:
                continue
            if rec is None:
                self.step("merge", "", "current head not verified here yet", n)
                continue
            reason = None
            if pr.get("isDraft"):
                reason = "draft"
            elif pr.get("baseRefName") != "main":
                reason = f"based on {pr.get('baseRefName')}, not main"
            elif not rec.get("safe"):
                reason = "verify was not safe: " + ("; ".join(rec.get("reasons") or [])[:160]
                                                    or ", ".join(rec.get("failures") or [])[:160])
            if reason is None:
                view = json.loads(self.seams.gh("pr", "view", str(n), "--repo", self.slug, "--json",
                                                "files,comments,headRefOid,author,body,labels") or "{}")
                if view.get("headRefOid") and view["headRefOid"] != sha:
                    self.step("merge", "", "head moved since the verify", n)
                    continue
                built = merge_builder.row_builder(  # who may not clear its holds
                    merge_review._row_log(self.repo, pr["headRefName"]))
                if merge_hold_clear.view_holds(       # the gate's own predicate
                        view, merge_peer_evidence.trusted_logins(self.settings), head=sha,
                        builder=built):
                    reason = "a needs-robert: comment"
                else:
                    diff = self.seams.gh("pr", "diff", str(n), "--repo", self.slug) or ""
                    reason = cloud_hold([f.get("path", "") for f in view.get("files") or []], diff)
                if reason is None:
                    # the verify above ran on this install: its platform must
                    # satisfy the PR's flag (pr_platform, docs/VERIFY.md)
                    from agentflow_loop import pr_platform
                    flags = {"body": view.get("body", pr.get("body")),
                             "labels": view.get("labels", pr.get("labels"))}
                    reason = pr_platform.pre_hold(flags, getattr(self.seams, "platform", None))
                reason = reason or merge_review.review_hold(
                    self.settings, self.repo, pr["headRefName"], sha, view)
            if reason:
                self.step("merge", "", f"held for Robert: {reason}", n)
                if reason != "draft" and (n, sha, reason) not in self.facts.listed:
                    self.brief.append(f"cloud PR #{n} waits for Robert: {reason}")
                    self.record({"kind": "listed", "pr": n, "sha": sha, "reason": reason})
                    self.facts.listed.add((n, sha, reason))
                continue
            if self.dry:
                self.step("merge", f"would merge #{n} at {sha[:7]}", rec.get("line", ""), n)
                continue
            if self.seams.gh("pr", "merge", str(n), "--repo", self.slug, "--merge",
                             "--match-head-commit", sha) is None:
                self.step("merge", "", "gh pr merge failed (head moved or not mergeable)", n)
                continue
            self.record({"kind": "merged", "pr": n, "sha": sha, "line": rec.get("line", "")})
            self.facts.merged.add(n)
            self.step("merge", f"merged #{n}", rec.get("line", ""), n)
            self.brief.append(f"cloud PR #{n} merged: {rec.get('line', '')}")
            self.mail(f"cloud-watch merged #{n} at {sha[:7]}: {rec.get('line', '')}")

    # -- liveness ------------------------------------------------------------------------------

    def liveness_lane(self) -> None:
        peer = cloud_peer(self.settings)
        if peer is None:
            self.step("liveness", "", "off: no [collective] cloud_peer (or peers entry with "
                                      "install = \"claude-cloud\") in agentflow.toml")
            return
        status = self.seams.tailscale_status()
        if status is None:
            self.step("liveness", "", "tailscale is not available here (`tailscale status "
                                      "--json` failed); nothing counted")
            return
        online = peer_online(status, peer)
        live = self.state.setdefault("liveness", {})
        if online:
            if live.get("misses"):
                self.brief.append("claude-cloud is back on the tailnet")
            live.update(misses=0, outage=None)
            self.step("liveness", "", "claude-cloud is on the tailnet")
            return
        live["misses"] = int(live.get("misses") or 0) + 1
        live["outage"] = live.get("outage") or self.now.isoformat(timespec="minutes")
        if live["misses"] < MISSES_FOR_OUTAGE:
            self.step("liveness", "", f"claude-cloud missing ({live['misses']} beat); "
                                      f"an outage is {MISSES_FOR_OUTAGE} beats running")
            return
        # Off the tailnet is not an outage any more: the cloud's mail rides the git relay and
        # Robert mints no keys (2026-09-24: "What key? I'm not doing it."). One brief line
        # per outage, no note, no message to Robert.
        if live["outage"] in self.facts.told:
            self.step("liveness", "", f"claude-cloud off the tailnet since {live['outage']}; "
                                      "its mail rides the relay")
        elif self.dry:
            self.step("liveness", "would note it in the brief",
                      "claude-cloud off the tailnet 2 beats; its mail rides the relay")
        else:
            self.brief.append(f"claude-cloud is off the tailnet since {live['outage']}; its "
                              f"mail rides the git relay ({RELAY_BRANCH}) - nothing to do "
                              "(docs/MAILBOX.md)")
            self.record({"kind": "told", "outage": live["outage"]})  # told = in the brief once
            self.facts.told.add(live["outage"])
            self.step("liveness", "noted in the brief", "claude-cloud off the tailnet; mail "
                                                        "rides the relay")
        self.mint_lane(live["outage"])

    def mint_lane(self, outage: str) -> None:
        """With `[tailnet] mint_for` naming the cloud peer (and the sealed OAuth client
        Robert made once): mint it one key per outage, sealed and mailed - no human in
        the loop."""
        from agentflow_loop import tailnet
        cfg = tailnet.block(self.settings)
        wanted = cfg.get("mint_for") or []
        if self.peer_name not in ([wanted] if isinstance(wanted, str) else list(wanted)):
            return
        if outage in self.facts.minted:
            return
        if self.dry:
            self.step("liveness", "would mint a key", f"[tailnet] mint_for has {self.peer_name}")
            return
        try:
            line = self.seams.mint(self.peer_name)
        except Exception as exc:                                         # noqa: BLE001
            self.step("liveness", "", f"could not mint a tailnet key: {exc}")
            return
        self.record({"kind": "minted", "outage": outage})
        self.facts.minted.add(outage)
        self.step("liveness", "minted a key", line)
        self.brief.append(f"cloud-watch: {line}")

    # -- inbox + answers -----------------------------------------------------------------------

    def inbox_lane(self) -> list[tuple[str, str]]:
        """New (source id, text) items from the cloud: notes for this install and its mail."""
        items: list[tuple[str, str]] = []
        snap = self.seams.snapshot(self.repo)
        old = self.state.get("notes")
        if old is None:
            self.step("inbox", "", f"first look: {len(snap.get('notes') or {})} notes remembered, "
                                   "none surfaced")
        else:
            for name in sorted(set(snap.get("notes") or {}) - set(old)):
                text = self.seams.show_note(self.repo, name)
                if not (written_for_local(text, self.tags) or written_by_cloud(text)):
                    continue
                items.append((f"note:{name}", text))
                self.brief.append(f"note for this install: docs/notes/{name}: "
                                  f"{snap['notes'][name]}")
                for q in questions(text):
                    self.brief.append(f"question in {name}: {q}")
                self.step("inbox", "surfaced", f"docs/notes/{name}")
        self.state["notes"] = sorted(snap.get("notes") or {})
        try:
            msgs = self.seams.read_mail(
                self.box, mailbox_client.cursor_pair(self.state.get("mail_since")))
        except Exception as exc:                                         # noqa: BLE001
            self.step("inbox", "", f"mailbox not read: {exc}")
            return items
        cursor = mailbox_client.cursor_pair(self.state.get("mail_since"))
        for m in msgs:
            cursor = mailbox_client.advance_cursor(cursor, [m])
            self.state["mail_since"] = {"seq": cursor[0], "key": cursor[1]}
            if m.get("from") != self.peer_name:
                continue
            mail_id = m.get("id") or m.get("mid")
            items.append((f"mail:{mail_id}", m.get("text", "")))
            self.brief.append(f"cloud mail #{mail_id}: {m.get('text', '')[:200]}")
            for q in questions(m.get("text", "")):
                self.brief.append(f"question from {self.peer_name} (#{mail_id}): {q}")
            self.step("inbox", "surfaced", f"cloud mail #{mail_id}")
        return items

    def answer_lane(self, items: list[tuple[str, str]], prs: list[dict]) -> None:
        heads = {p["number"]: p["headRefOid"] for p in prs}
        by_pr = {}
        for sha, rec in self.facts.verified.items():
            if heads.get(rec.get("pr")) in (None, sha):
                by_pr[rec.get("pr")] = rec
        for source, text in items:
            for n in pr_refs(text):
                rec = by_pr.get(n)
                if rec is None or (n, rec["sha"]) in self.facts.answered:
                    continue
                reply = (f"#{n} at {rec['sha'][:7]} verified on the laptop: "
                         + (rec.get("line") or "NOT safe - " + ", ".join(rec.get("failures") or [])[:300]))
                if self.dry:
                    self.step("answer", f"would answer #{n}", f"asked in {source}", n)
                    continue
                how = "mailbox" if self.mail(reply, topic=f"pr-{n}-verified") \
                    else ("PR comment" if self.comment(n, reply) else "")
                if how:
                    self.record({"kind": "answered", "source": source, "pr": n,
                                 "sha": rec["sha"], "via": how})
                    self.facts.answered.add((n, rec["sha"]))
                    self.step("answer", f"answered #{n} by {how}", f"asked in {source}", n)

    def mail(self, text: str, topic: str = "") -> bool:
        if self.dry:
            return True
        ledger = producer_ledger.SendLedger(self.state_dir)
        if ledger.seen(self.peer_name, text):
            return True                     # identical text went out inside the window
        try:
            self.seams.send_mail(self.peer_name, text, topic=topic)
        except Exception:                                                # noqa: BLE001
            return False
        ledger.remember(self.peer_name, text)
        return True

    # -- all of it -----------------------------------------------------------------------------

    def run(self) -> None:
        self.slug = self.seams.slug(self.repo)
        prs: list[dict] = []
        if not self.slug:
            self.step("verify", "", "no GitHub origin to read PRs from")
        elif self.slug.split("/")[-1] in merge_ready.PROTECTED:
            self.step("verify", "", f"{self.slug} is protected; never touched here")
            self.slug = None
        else:
            got = self.prs()
            if got is None:
                self.step("verify", "", "gh pr list failed - is gh installed and logged in "
                                        "(`gh auth status`)?")
            else:
                prs = got
                if not prs:
                    self.step("verify", "", "no open cloud PRs")
                self.verify_lane(prs)
                if self.merges_on:
                    self.merge_lane(prs)
                else:
                    self.step("merge", "off",
                              f"peer {self.peer.get('hostname') or self.peer_name} has "
                              + (merge_problem(self.peer) or "merge = false")
                              + " - verifies and comments, never merges")
        self.liveness_lane()
        items = self.inbox_lane()
        if self.slug:
            self.answer_lane(items, prs)
        if not self.dry:
            save_state(self.state_dir, self.state)
            if self.brief:
                self.seams.brief("\n".join(self.brief))


# ---- the machine-touching defaults ----------------------------------------------------------

def _tailscale_status() -> dict | None:
    try:
        r = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True,
                           timeout=20, stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        return json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def default_seams(settings, repo: Path) -> SimpleNamespace:
    from agentflow_board.prs import _gh
    from agentflow_loop import brief as brief_mod
    from agentflow_loop import news, pacing, plugins
    from agentflow_loop import verify as verify_mod

    box = local_box(settings)

    def mailbox():
        s = mailbox_client.settings(_dq_env(settings), actor=box)
        if not s.hubs or not s.token_file:
            raise mailbox_client.MailboxError("no [mailbox] hub_url/token_file")
        return s.hubs, mailbox_client.token(s.token_file)

    def read_mail(name, since):
        hubs, tok = mailbox()
        return mailbox_client.read(hubs, tok, name, since)

    def send_mail(to, text, topic=""):
        from agentflow_loop import mailbox_relay
        env = _dq_env(settings)
        s = mailbox_client.settings(env, actor=box)
        return mailbox_relay.send_any(s, mailbox_client.config_block(env), to, text,
                                      topic=topic)

    def mint(install):
        from agentflow_loop import tailnet
        s = mailbox_client.settings(_dq_env(settings), actor=box)
        block = mailbox_client.config_block(_dq_env(settings))

        def send(to, text):
            from agentflow_loop import mailbox_relay
            via, mid, _ = mailbox_relay.send_any(s, block, to, text)
            return f"minted a one-hour key for {to}, sealed, mailed #{mid} ({via})"

        return tailnet.mint_for(settings, install, repo=repo, send=send)

    return SimpleNamespace(
        gh=_gh, slug=merge_ready.slug_of, mint=mint,
        verify=lambda branch, base, sha=None: cloud_watch_tier.tiered_verify(
            repo, branch, base, verify=verify_mod.verify, expected_sha=sha, settings=settings,
            timing=pacing.recorder(settings.state_dir, "verify", branch)),   # smart timers
        render=verify_mod.render,
        tailscale_status=_tailscale_status,
        notify=lambda text: plugins.build_notifier(settings).notify(text),
        snapshot=lambda r: news.snapshot(r),
        show_note=lambda r, name: news._git(r, "show", f"origin/main:docs/notes/{name}"),
        read_mail=read_mail, send_mail=send_mail,
        brief=lambda text: brief_mod.append(settings.brief_file, "cloud-watch", text))


def beat(settings, repo: Path, *, seams=None, dry_run: bool = False,
         now: datetime | None = None) -> Beat | None:
    """One beat; None when another beat holds the lock (a dry run never takes it)."""
    now = now or datetime.now().astimezone()
    seams = seams or default_seams(settings, repo)
    if not dry_run and not take_lock(Path(settings.state_dir), now.timestamp()):
        return None
    try:
        b = Beat(settings, repo, seams, dry_run=dry_run, now=now)
        b.run()
        return b
    finally:
        if not dry_run:
            drop_lock(Path(settings.state_dir))


def render(b: Beat | None, *, why: bool) -> str:
    if b is None:
        return "cloud-watch: another beat is running (its lock is fresh); nothing done"
    head = "cloud-watch" + (" --why" if why else " (dry run)" if b.dry else "")
    lines = [head]
    for s in b.steps:
        if not s.action and not why:
            continue
        who = f"#{s.pr} " if s.pr else ""
        lines.append(f"  {s.lane:<8} {who}{s.action or 'skip'}: {s.why}")
    if len(lines) == 1:
        lines.append("  nothing to do")
    return "\n".join(lines)


def main(settings, args) -> int:
    dry = bool(args.dry_run or args.why)
    b = beat(settings, Path(args.repo), dry_run=dry)
    print(render(b, why=bool(args.why)))
    return 0
