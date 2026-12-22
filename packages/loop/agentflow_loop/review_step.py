"""The review step (design point B) and the removed-tests waiver (design point C) of
docs/superpowers/specs/2026-09-27-auto-verify-merge.md. Runs after verify_lane stored a
"safe" report for a Review directive's CURRENT head sha: one headless Claude review
(sonnet by default) through the same headless.run + act.apply path the tick's review
fallback already uses, its structured verdict saved beside the markdown note, and
NEEDS_CHANGES sent back exactly once through the tick's existing auto-retry edge.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import integrity, verify_lane
from directive_queue_mcp import queue_block as dq_queue_block

VERDICTS = ("MERGE", "MERGE_WITH_NITS", "NEEDS_CHANGES")
TEST_SOURCES = frozenset({"peer-comment", "ledger", "independent-verify", "verify-lane"})
SEND_BACK_MARKER = dq_queue_block.AUTO_RETRY_MARKER      # "auto-retry 1/1:" - the one legal
                                                          # once-only Blocked -> Queued for the tick
_REMOVED_RE = re.compile(r"^removed tests in (?P<path>\S+): (?P<names>.+)$")
_DELETED_RE = re.compile(r"^deleted test file (?P<path>\S+)$")


@dataclass(frozen=True)
class Pending:
    candidate: verify_lane.Candidate
    report: dict            # the stored D1 report for candidate.sha


def verdict_path(reviews: Path, repo: str, branch: str, sha: str) -> Path:
    return Path(reviews) / f"{repo}--{verify_lane._slug(branch)}@{sha}.json"


def stored_verdict(reviews: Path, repo: str, branch: str, sha: str) -> dict | None:
    try:
        data = json.loads(verdict_path(reviews, repo, branch, sha).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None                              # corrupt = absent, exactly like stored_report
    return data if isinstance(data, dict) and data.get("verdict") in VERDICTS else None


def save_verdict(reviews: Path, repo: str, branch: str, sha: str, verdict: dict) -> Path:
    from agentflow_loop import act
    return act.write_note(Path(reviews), verdict_path(reviews, repo, branch, sha).name,
                          json.dumps(verdict, indent=1) + "\n")


def missing_verdict() -> dict:
    """The fail-closed verdict a run with no usable structured review gets -
    never silently MERGE."""
    return {"verdict": "NEEDS_CHANGES", "removed_tests": [],
            "findings": [{"file": "-", "line": None,
                          "scenario": "reviewer returned no structured verdict"}]}


def reviewable(report: dict) -> bool:
    """A report is reviewable when it is safe, OR when its ONLY reasons are removal-shaped
    integrity findings (design point C: the reviewer decides those). Any other reason -
    failures, a conflict, a skip on the default suite, a non-removal integrity finding -
    is not the reviewer's call and the report waits for a new push."""
    if report.get("safe"):
        return True
    reasons = list(report.get("reasons") or [])
    if not reasons:
        return False
    return all(r.startswith("integrity: ") and integrity.is_removal(r[len("integrity: "):])
               for r in reasons)


def removed_test_names(report: dict) -> list[str]:
    """Every test name the integrity findings say was removed; a deleted test FILE contributes
    its path (the reviewer names the file as the "test")."""
    names: list[str] = []
    for f in report.get("integrity") or []:
        m = _REMOVED_RE.match(f)
        if m:
            names += [n.strip() for n in m.group("names").split(",") if n.strip()]
            continue
        m = _DELETED_RE.match(f)
        if m:
            names.append(m.group("path"))
    return names


def waiver(report: dict, verdict: dict) -> tuple[bool, list[str]]:
    """(every removed test is individually named with a replacement AND a reason,
    [the ones that are not]). An empty removed list waives nothing and passes."""
    named = {str(e.get("test", "")).strip(): e for e in verdict.get("removed_tests") or []
             if isinstance(e, dict)}
    missing = [n for n in removed_test_names(report)
               if not (n in named and str(named[n].get("replacement", "")).strip()
                       and str(named[n].get("reason", "")).strip())]
    return not missing, missing


def merge_eligible(report: dict, verdict: dict, *, trusted_logins=()) -> bool:
    """What D3 will read: green (or removal-only, fully waived) AND a reviewer said merge.

    A test result is never the reviewer: a verdict built from one (a local
    verify, a peer's safe-merge line, a ledger result, a lane report) is refused
    whatever else it carries."""
    if verdict.get("source") in TEST_SOURCES:
        return False
    if verdict.get("source") == "review-comment":
        # the gate does not trust its callers: re-check the login against the
        # caller's trusted set and bind the verdict to the report's sha
        if not (verdict.get("login") in trusted_logins and verdict.get("sha")
                and verdict.get("sha") == report.get("sha")):
            return False
    if verdict.get("verdict") not in ("MERGE", "MERGE_WITH_NITS"):
        return False
    if report.get("safe"):
        return True
    return reviewable(report) and waiver(report, verdict)[0]


def salvage_result(text: str) -> dict | None:
    """A review-verdict-shaped result rescued from output the strict contract
    parse dropped (a.8): a fenced ```json block carrying a "review" dict with
    a valid verdict, or a bare {"verdict": ...} block, or an earlier
    contract-shaped block before a trailing verdict-only one. None when
    nothing verdict-shaped parses."""
    text = text or ""
    contract = review = None
    for match in re.finditer(r"```json\s*", text):
        start = match.end()
        try:
            data, _ = json.JSONDecoder().raw_decode(text, start)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if "summary" in data:
            contract = data
        rv = data.get("review")
        if isinstance(rv, dict) and rv.get("verdict") in VERDICTS:
            review = rv
        elif data.get("verdict") in VERDICTS:
            review = {"verdict": data["verdict"],
                      "findings": data.get("findings") or [],
                      "removed_tests": data.get("removed_tests") or []}
    if contract is None and review is None:
        return None
    out = dict(contract or {})
    out.setdefault("summary", f"review verdict: "
                              f"{(review or {}).get('verdict', '?')}")
    out.setdefault("details_md", "")
    if review is not None:
        out["review"] = review
    elif "review" not in out:
        out["review"] = missing_verdict()
    return out


def pending(workspace_root: Path, state_dir: Path, reviews: Path, seams) -> list[Pending]:
    out = []
    for c in verify_lane.candidates(workspace_root, seams):
        report = verify_lane.stored_report(state_dir, c.repo, c.branch, c.sha)
        if report is None or not reviewable(report):
            continue
        if stored_verdict(reviews, c.repo, c.branch, c.sha) is not None:
            continue
        out.append(Pending(c, report))
    return out


def trigger_for(p: Pending, workspace_root: Path) -> dict:
    """The inbox-shaped trigger act.apply and headless.build_prompt already read
    (`kind`, `repo`, `file`, `branch`, `sha`, `path`, `base`, `workdir`, `id`)."""
    return {"id": f"review-verdict-{p.candidate.repo}-{Path(p.candidate.file).stem}-{p.candidate.sha[:7]}",
            "kind": "review-verdict", "repo": p.candidate.repo, "file": p.candidate.file,
            "path": str(p.candidate.path), "branch": p.candidate.branch, "sha": p.candidate.sha,
            "base": p.candidate.base_branch, "base_branch": p.candidate.base_branch,
            "workdir": str(Path(workspace_root) / p.candidate.repo),
            "integrity": "; ".join(p.report.get("integrity") or []) or "none"}


def send_back_note(verdict: dict) -> str:
    """One line: the marker the tick's auto-retry edge requires, then the findings."""
    finds = "; ".join(f"{f.get('file')}:{f.get('line') or '?'} {f.get('scenario')}"
                      for f in verdict.get("findings") or [] if isinstance(f, dict)) or "no findings listed"
    return f"{SEND_BACK_MARKER} review NEEDS_CHANGES - {finds}"[:1000]


def default_seams() -> SimpleNamespace:
    from agentflow_loop import verify as verify_mod
    return SimpleNamespace(scan=None, git=verify_mod._git)
    # scan is filled in by run_one from directive_queue_mcp.scanner - kept as a
    # separate seam field so tests can fake it without importing that package.


def _pulse(settings, line: str) -> None:
    """One log line on the tick's own pulse; a log failure never eats the verdict."""
    from agentflow_loop import tick
    try:
        tick._log(settings, line)
    except Exception:                                                    # noqa: BLE001
        pass


# --- [dispatch.escalation]: the graded-miss lane bump --------------------------


def _floor_token(cfg: str | None, agent: str) -> str | None:
    """The model token of a measured floor config ("devin:swe-1.5" ->
    "swe-1.5"), only when the floor was measured under `agent`."""
    name, _, rest = str(cfg or "").partition(":")
    token = rest.split(":", 1)[0]
    return token if name == agent and token else None


def _lane_maps() -> tuple[dict, dict]:
    """(row-token -> lane, lane -> row value) the bump needs, from this
    install's dispatch config: the claude lane table (rows spell lane names)
    plus the devin cheap/default slugs (rows spell catalog slugs; "strong" is
    no row at all)."""
    from directive_queue_mcp import config as qconfig
    fwd = {}
    rev = {}
    for name, slug in qconfig.claude_lanes().items():
        fwd[name] = name
        fwd[str(slug).lower()] = name
        rev[name] = name
    cheap, default = qconfig.cheap_model(), qconfig.default_model()
    if cheap:
        fwd[str(cheap).lower()] = "cheap"
        rev["cheap"] = cheap
    if default:
        fwd[str(default).lower()] = "default"
        rev["default"] = default
    rev["strong"] = None
    return fwd, rev


def _escalation_target(escalation, pol, fam, state, run, floors, deps, repo):
    """(from_lane, to_lane, model-row value) for the bump this requeue takes,
    or (None, None, None): budget spent, already at the top lane, a row the
    orders cannot place, an author-set `Model` pin the policy never moves, or
    a claude bump that would lift a child over its parent's lane ceiling (§3.4
    holds going up too - service._lane_ceiling_error would refuse the dispatch
    and leave a held Approved row, so the bump refuses first)."""
    reason = "review NEEDS_CHANGES"
    if not escalation.should_escalate("unresolved", reason,
                                      escalation.tier_ups_used(state.log), pol):
        return None, None, None
    if escalation.author_pin(state):
        # An unstamped `Model` row is the author's pin: the policy chose no
        # lane for this directive, so a graded miss has nothing to bump.
        return None, None, None
    from directive_queue_mcp import config as qconfig, runner as qrunner
    fwd, rev = _lane_maps()
    frm = escalation.lane_of_row(
        state.model, state.kind, state.assigned_to, row_to_lane=fwd,
        kind_lane=qconfig.CLAUDE_KIND_LANES.get(str(state.kind or "").lower()),
        default_lane=qconfig.claude_default_lane(),
        run_lane=(run or {}).get("lane"), run_model=(run or {}).get("model"))
    if frm is None and str(state.assigned_to or "").startswith("devin"):
        # A devin run on the family's measured floor slug is the cheap attempt
        # even when that slug is neither the cheap nor the default pin.
        run_model = (run or {}).get("model")
        if run_model and run_model == _floor_token(floors.get(fam), "devin"):
            frm = "cheap"
    to = escalation.next_lane(frm)
    if to is None:
        return None, None, None
    if state.parent and str(state.assigned_to or "").startswith("claude"):
        parent = deps.read_state(repo, str(state.parent))
        if parent is not None:
            if str(parent.assigned_to or "") in \
                    qrunner.CLAUDE_AGENTS + ("claude-cloud",):
                parent_lane = (qconfig.claude_lane_for(parent.model)
                               or qconfig.claude_default_lane())
            else:
                parent_lane = None
            if (to in ("opus", "fable") and parent_lane not in ("opus", "fable")) or (
                    parent_lane is not None
                    and qconfig.CLAUDE_LANE_RANK.get(to, 1)
                    > qconfig.CLAUDE_LANE_RANK.get(parent_lane, 1)):
                return None, None, None
    return frm, to, rev.get(to)


def _maybe_escalate(settings, deps, p: Pending) -> None:
    """NEEDS_CHANGES is eval_stats' "unresolved" - the one graded miss the
    [dispatch.escalation] policy may bump a lane on; that is the decision for
    now, and eval_stats hidden-check miss is the future stricter source for
    unresolved. Called while the row is
    Blocked, before the marked requeue: the bumped Model row is then checked
    by the Queued write's own model gate, and the stamp line lands under the
    requeue entry _auto_retry's Approved leg reads. Advisory like the rest of
    the send-back: a refused stamp or an unreadable read never eats the
    requeue."""
    try:
        from agentflow_loop import escalation
        pol = escalation.policy_for(settings)
        stamp = getattr(deps, "stamp_escalation", None)
        read_state = getattr(deps, "read_state", None)
        if not pol.enabled or stamp is None or read_state is None:
            return
        fam = escalation.family_of(p.candidate.file, pol.families)
        if fam is None:
            return
        floors = escalation.measured_floors()
        if pol.require_floor and fam not in floors:
            return
        state = read_state(p.candidate.repo, p.candidate.file)
        if state is None:
            return
        last_runs = getattr(deps, "last_runs", None)
        run = ((last_runs() or {}).get((str(p.candidate.repo).lower(),
                                       str(p.candidate.file).lower()))
               if last_runs else None) or {}
        frm, to, model = _escalation_target(escalation, pol, fam, state, run,
                                            floors, deps, p.candidate.repo)
        if to is None:
            return
        stamp(p.candidate.repo, p.candidate.file, lane_from=frm, lane_to=to,
              reason="review NEEDS_CHANGES", model=model)
    except Exception:                                                # noqa: BLE001
        pass


def _send_back(settings, deps, p: Pending, verdict: dict) -> None:
    """NEEDS_CHANGES -> Review -> Blocked -> Queued -> Approved, all through the
    queue's own edges and the tick's once-only auto-retry marker.

    The Blocked write is any-actor with a note - and its note must NOT carry
    the marker: _auto_retry's Blocked -> Queued leg refuses when the log
    already holds one, so the findings land there unmarked. The Queued and
    Approved writes carry the marker: the first is legal while the log has no
    earlier marker, the second while the last entry is the tick's own marker
    requeue. A second NEEDS_CHANGES on the same directive finds the marker
    already in the log, the Queued write is refused, and the row stays
    Blocked - the spec's "one retry, then Blocked" with zero new edges.
    """
    repo, file = p.candidate.repo, p.candidate.file
    marker_note = send_back_note(verdict)
    plain_note = marker_note[len(SEND_BACK_MARKER):].strip()
    try:
        blocked = deps.set_status(repo, file, "Blocked", "Review", note=plain_note)
    except Exception as exc:                                             # noqa: BLE001
        _pulse(settings, f"review-step: {repo}/{file} block write raised {exc}")
        return
    if isinstance(blocked, dict) and "error" in blocked:
        _pulse(settings, f"review-step: {repo}/{file} block write refused: {blocked['error']}")
        return
    _maybe_escalate(settings, deps, p)          # the [dispatch.escalation] lane bump
    try:
        queued = deps.set_status(repo, file, "Queued", "Blocked", note=marker_note)
        if isinstance(queued, dict) and "error" in queued:
            _pulse(settings, f"review-step: {repo}/{file} stays Blocked - "
                             f"second NEEDS_CHANGES ({queued['error']})")
            return
        approved = deps.set_status(repo, file, "Approved", "Queued", note=marker_note)
        if isinstance(approved, dict) and "error" in approved:
            _pulse(settings, f"review-step: {repo}/{file} stays Queued - "
                             f"approve refused ({approved['error']}); it waits for Robert")
            return
    except Exception as exc:                                             # noqa: BLE001
        _pulse(settings, f"review-step: {repo}/{file} send-back raised {exc}")


def run_one(settings, deps, *, seams=None, now=None, notify_fn=None) -> dict | None:
    """One pass: review at most one candidate whose current head sha has a
    reviewable report and no stored verdict yet, through the same lock
    discipline verify_lane.run_one uses (take the lane lock; None when held).
    Returns the saved verdict dict (with merge_eligible), or None when nothing
    ran - nothing pending, the lock held elsewhere, or the headless run itself
    produced no result (act.apply already logged that failure; the candidate
    simply pends again next pass)."""
    if seams is None:
        from directive_queue_mcp import scanner
        seams = default_seams()
        seams.scan = lambda root: scanner.scan_workspace(Path(root))
    now = now or datetime.now(timezone.utc)
    workspace = Path(settings.workspace)
    state_dir = Path(settings.state_dir)
    reviews = Path(settings.reviews)
    holder = getattr(settings, "name", "") or "verify-lane"
    if not verify_lane.try_lock(state_dir, holder):
        return None
    try:
        todo = pending(workspace, state_dir, reviews, seams)
        if not todo:
            return None
        p = todo[0]
        trig = trigger_for(p, workspace)
        _vlane = getattr(settings, "verify_lane", None) or {}
        trig["model"] = _vlane.get("review_model", "sonnet")
        # review_harness=devin runs the same verdict contract through `devin -p`
        # under the read-only role config instead of the claude headless.
        trig["harness"] = _vlane.get("review_harness", "claude")
        # The 30 GB state-drive floor gates every headless start
        # (AgentFlow_Devin_Store_Janitor_Directive item 4); the candidate
        # simply pends again next pass.
        try:
            from agentflow_loop import disk_pressure as _dp
            _hold = _dp.floor_hold(_dp.state_free_gb(settings),
                                   _dp.HEADLESS_MIN_FREE_GB, "headless review")
        except Exception:                                                # noqa: BLE001
            _hold = None
        if _hold is not None:
            _pulse(settings, f"review-step: {_hold}; "
                             f"{p.candidate.repo} verdict waits")
            return None
        result, raw = deps.run_headless(trig)
        from agentflow_loop import act
        outcome = act.apply(trig, result, raw, now, reviews=reviews,
                            notify_fn=notify_fn or (lambda *a, **k: ""),
                            set_status=deps.set_status)
        if result is None:
            _pulse(settings, f"review-step: {p.candidate.repo}/{p.candidate.branch} @ "
                             f"{p.candidate.sha[:7]} -> no verdict ({outcome})")
            return None
        review = trig.get("_review") or missing_verdict()
        names = removed_test_names(p.report)
        ok, missing = waiver(p.report, review)
        saved = {**review, "sha": p.candidate.sha, "repo": p.candidate.repo,
                 "branch": p.candidate.branch,
                 "reviewed_at": now.isoformat(timespec="seconds"),
                 "waived": [n for n in names if n not in missing], "unwaived": missing,
                 "merge_eligible": merge_eligible(p.report, review)}
        # CHANGES-NEEDED recorded by hand while this run was going stands
        held = stored_verdict(reviews, p.candidate.repo, p.candidate.branch, p.candidate.sha)
        if held and held["verdict"] == "NEEDS_CHANGES" and saved["verdict"] != "NEEDS_CHANGES":
            _pulse(settings, f"review-step: {p.candidate.repo}/{p.candidate.branch} @ "
                             f"{p.candidate.sha[:7]} keeps the stored NEEDS_CHANGES")
            return {**held, "merge_eligible": False}
        save_verdict(reviews, p.candidate.repo, p.candidate.branch, p.candidate.sha, saved)
        if saved["verdict"] == "NEEDS_CHANGES":
            _send_back(settings, deps, p, saved)
        if saved["merge_eligible"]:
            why = "merge-eligible"
        else:
            why = f"not eligible: {saved['verdict']}"
            if missing:
                why += f", unwaived: {', '.join(missing)}"
        _pulse(settings, f"review-step: {p.candidate.repo}/{p.candidate.branch} @ "
                         f"{p.candidate.sha[:7]} -> {saved['verdict']} [{why}]")
        return saved
    finally:
        verify_lane.release_lock(state_dir, holder)
