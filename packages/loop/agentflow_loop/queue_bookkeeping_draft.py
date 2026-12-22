"""Step (d) of the tick's queue bookkeeping: Draft -> Queued promotion
(Draft_Promotion_Sweep_Directive, 2026-11-20).

Robert (2026-11-20, devin-tower-overseer pane): "check ALL Repos for work,
even Drafts. We need something to find and process Drafts into the Queue."
A manual sweep the same day found 153 live Draft rows across the workspace:
~49 complete and dispatchable, ~60 legitimately held and ~24 needing Robert.
Nothing in the harness looked at Drafts - finished specs sat invisible until
someone grepped for them by hand. This step is the mechanical part of that
sweep, sibling to queue_bookkeeping's (a)/(b)/(c) steps and flag/dry-run
shaped the same way: `[queue] bookkeeping_draft` +
`bookkeeping_draft_dry_run` (flag default off, dry-run default on), so
Robert flips the dry-run only after reading the plan lines - the 2026-11-18
pause precedent.

Each pass walks the scan's Draft rows (explicit `| Status | Draft |` only -
ADR-001: never infer status). The mechanical filters run first, no
judgment, cheapest to most expensive:

  - a protected repo is skipped, a board-inactive one (parked/done/archived
    tier, the workspace registry refill._inactive_repos already reads)
    is held;
  - a declared `Depends on` still unmet (the queue's own gate,
    gates.offline_seams - no fetches inside the tick);
  - an unexpanded `Refill_*` stub (a thin file, or one of the literal stub
    markers - a small literal list, logged so Robert can tune it);
  - an explicit hold phrase on the row (`HOLD_PHRASES`, same discipline);
  - an unreadable file or a check that cannot run defaults to hold - the
    sweep never guesses.

Then the escalation read: a promotable-looking row carrying a Robert-only
marker (`ESCALATE_PHRASES` - awaiting-Robert or live-data/production
wording - or a non-trivial `## Required from User` section) is never
promoted. It is counted in out["escalate"] and digested to the install's
overseer once per repo per day through
bookkeeping_escalations.send_draft_digest_once - "N Drafts look ready but
are gated - review?"

Then the lint gate: the same directive_lint.lint(dispatch=True) the approve
path runs; a Draft with error-level findings is reported in out["held"],
never promoted.

Survivors promote Draft -> Queued through the queue's own set_status verb
(expected_status="Draft", a note naming the sweep), so every refusal the
service already knows how to make stays a refusal - CAS, repoman grants,
protected repos. Promotion stops at Queued: approve stays on the existing
approve path (bands, the delegate envelope and the WIP caps all still
apply). `[queue] draft_promote_max` optionally caps promotions per pass
(unset/0 = uncapped) so a backlog cannot flood the dispatch gates in one
tick.

No new ledger kind: counts ride the existing bookkeeping pass summary and
the digest dedupe rides bookkeeping-escalations.json. No auto-Done and no
status writes outside the queue block (ADR-003).
"""

from __future__ import annotations

import re
from pathlib import Path

from directive_queue_mcp import config as queue_config
from agentflow_loop import bookkeeping_escalations

#: The step's flag pair, named beside its siblings in queue_bookkeeping.
DRAFT_FLAG = "bookkeeping_draft"

#: The optional per-pass promotion cap: `[queue] draft_promote_max`.
#: Unset, 0, negative or malformed reads uncapped.
DEFAULT_PROMOTE_MAX = 0

#: A `Refill_*` directive this short is still the stub the refill pass wrote.
STUB_MAX_WORDS = 40
#: The literal markers an unexpanded refill stub carries. A hit is logged
#: verbatim so Robert can tune the list.
STUB_MARKERS = ("expand me", "expand this stub",
                "drafted by the queue's refill pass")

#: The explicit hold phrases a human or overseer writes to keep a Draft
#: parked - checked against the whole directive text (the status log is
#: inside it, and "approve one at a time"-style pacing lives in the body as
#: often as the log). A small literal list, logged so Robert can tune it.
HOLD_PHRASES = ("stays draft", "hold dispatch", "approve one at a time",
                "draft-only pacing")

#: Robert-only markers on an otherwise promotable row: it is never promoted -
#: counted and digested to the overseer instead (escalate, don't guess).
#: Kept to qualified phrases so the no-secrets rule and "non-production"
#: boilerplate cannot false-fire; a false positive costs one digest row,
#: never a promotion - ambiguous rows default to hold by design.
ESCALATE_PHRASES = (
    "awaiting robert", "needs robert", "robert must",
    "live data", "live-data", "live credential", "real credential",
    "live token", "prod token", "production token",
    "production data", "prod data", "production service",
    "deploy to production", "production deploy", "production mutation",
    "attended step", "attended acceptance",
)

_REQUIRED_RE = re.compile(r"^##\s+Required from User\s*$",
                          re.IGNORECASE | re.MULTILINE)
_HEADING_RE = re.compile(r"^##\s", re.MULTILINE)
#: What a Required-from-User section looks like when the run needs nothing:
#: "none"/"n/a"/"nothing", or the template boilerplate
#: "Approve or reject (`Queued` -> `Approved`); the run itself needs nothing
#: else." Every content line must match for the section to read clean.
_REQUIRED_BENIGN_RE = re.compile(
    r"^(?:none|n/a)\.?$|nothing|approve or reject|needs nothing",
    re.IGNORECASE)


def _promote_max(queue: dict) -> int | None:
    """`[queue] draft_promote_max` as a bound; absent/0/negative/malformed
    reads uncapped - the cap is opt-in."""
    raw = (queue or {}).get("draft_promote_max", DEFAULT_PROMOTE_MAX)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _refill_stub(file: str, text: str) -> str | None:
    """The reason a Refill_* row is still the unexpanded stub, else None.
    A `Refill_*` filename alone is not a hold - a stub a human expanded into
    a real directive promotes like any other Draft."""
    if not Path(file).name.lower().startswith("refill_"):
        return None
    words = len(text.split())
    if words < STUB_MAX_WORDS:
        return f"unexpanded refill stub ({words} words < {STUB_MAX_WORDS})"
    marker = next((m for m in STUB_MARKERS if m in text.lower()), None)
    return f"unexpanded refill stub ({marker!r})" if marker else None


def _hold_phrase(text: str) -> str | None:
    """The first hold phrase on the row, or None."""
    low = text.lower()
    return next((p for p in HOLD_PHRASES if p in low), None)


def _required_user_gate(text: str) -> str | None:
    """A non-trivial `## Required from User` section is a Robert gate:
    every content line that is not the benign boilerplate ("none", "nothing",
    "approve or reject ...") marks the row. None when the section is absent
    or entirely benign."""
    match = _REQUIRED_RE.search(text)
    if match is None:
        return None
    body = text[match.end():]
    nxt = _HEADING_RE.search(body)
    if nxt:
        body = body[:nxt.start()]
    lines = []
    for line in body.splitlines():
        line = line.strip().lstrip("-*>").strip()
        if line and not line.startswith("<!--"):
            lines.append(line)
    if lines and all(_REQUIRED_BENIGN_RE.search(line) for line in lines):
        return None
    return "non-trivial Required from User" if lines else None


def _escalate_marker(text: str) -> str | None:
    """The Robert-only marker a promotable-looking row carries, or None."""
    gated = _required_user_gate(text)
    if gated:
        return gated
    low = text.lower()
    return next((p for p in ESCALATE_PHRASES if p in low), None)


def _deps_unmet(seams, repo: str, d, workspace, file: str):
    """The row's unmet `Depends on` lines via the seams' offline gate;
    None when the check itself cannot run (an exception reads as hold, never
    promote-on-a-guess). An empty list means every declared dep is met."""
    deps = tuple(getattr(d, "depends_on", None) or ())
    if not deps:
        return []
    try:
        return list(seams.deps_unmet(repo, d, workspace, file))
    except Exception:                                                   # noqa: BLE001
        return None


def _lint_errors(seams, d) -> list:
    """The approve path's directive-lint error findings (empty list = clean).
    A lint that cannot answer holds the row - a finding list it never
    produced is not a clean bill."""
    try:
        result = seams.directive_lint(getattr(d, "path", None))
        errors = getattr(result, "errors", None)
        if errors is None:
            return ["lint produced no errors list"]
        return list(errors)
    except Exception as exc:                                            # noqa: BLE001
        return [f"lint could not run: {exc}"]


def run(settings, directives, protected, dry_run: bool, log, seams, out,
        now) -> None:
    """(d) One Draft-promotion pass over the scan's Draft rows.

    Per-repo promote/held/escalate counts are logged as the pass's summary;
    the rows themselves land in out["promoted"] (applied), out["planned"]
    (dry-run), out["held"] and out["escalate"]."""
    # Lazy: queue_bookkeeping imports this module for the sweep() call; the
    # three helpers below live there and must not be bound at import time.
    from agentflow_loop.queue_bookkeeping import _call, _file, _label

    workspace = getattr(settings, "workspace", None) or queue_config.WORKSPACE_ROOT
    cap = _promote_max(getattr(settings, "queue", None) or {})
    try:
        inactive = frozenset(seams.inactive_repos() or ())
    except Exception as exc:                                            # noqa: BLE001
        # The registry cannot answer: promote nothing this pass - an
        # inactive-tier repo must never be queued on a failed read.
        inactive = None
        log(f"bookkeeping (d): inactive-repo registry unreadable ({exc}); "
            "repo-tier check is fail-closed this pass")
    gated: dict[str, list[str]] = {}
    counts: dict[str, dict] = {}
    promotions = 0

    def bucket(repo: str) -> dict:
        return counts.setdefault(repo, {"promote": 0, "held": 0, "escalate": 0})

    def hold(repo: str, item: str) -> None:
        bucket(repo)["held"] += 1
        out["held"].append(item)

    for d in directives:
        if _label(d) != "Draft":
            continue
        repo, file = getattr(d, "repo", None), _file(d)
        if not repo or not file:
            continue
        bucket(repo)
        if repo in protected:
            out["skipped"].append(f"{repo}/{file}: protected repo")
            continue
        if inactive is None or repo in inactive:
            hold(repo, f"{repo}/{file}: repo is archived/inactive")
            continue
        try:
            text = seams.read_text(getattr(d, "path", None))
        except Exception as exc:                                        # noqa: BLE001
            hold(repo, f"{repo}/{file}: unreadable ({type(exc).__name__})")
            continue
        unmet = _deps_unmet(seams, repo, d, workspace, file)
        if unmet is None:
            hold(repo, f"{repo}/{file}: depends_on check failed")
            continue
        if unmet:
            hold(repo,
                 f"{repo}/{file}: depends_on unmet ({'; '.join(unmet)})")
            continue
        reason = _refill_stub(file, text)
        if reason:
            hold(repo, f"{repo}/{file}: {reason}")
            continue
        phrase = _hold_phrase(text)
        if phrase:
            hold(repo, f"{repo}/{file}: hold phrase {phrase!r}")
            continue
        marker = _escalate_marker(f"{getattr(d, 'title', '') or ''}\n{text}")
        if marker:
            bucket(repo)["escalate"] += 1
            out["escalate"].append(f"{repo}/{file} ({marker})")
            gated.setdefault(repo, []).append(file)
            continue
        if cap is not None and promotions >= cap:
            hold(repo, f"{repo}/{file}: promote cap {cap} reached")
            continue
        errors = _lint_errors(seams, d)
        if errors:
            hold(repo,
                 f"{repo}/{file}: lint errors "
                 f"({'; '.join(str(e) for e in errors)})")
            continue
        bucket(repo)["promote"] += 1
        promotions += 1
        if dry_run:
            line = f"bookkeeping (d) would promote: {repo}/{file}"
            log(line)
            out["planned"].append(line)
            continue
        _call(out, log,
              lambda r, f: seams.set_status(
                  r, f, "Queued", "Draft",
                  note="bookkeeping (d) draft promotion sweep"),
              repo, file, out["promoted"], "(d) promote Draft")

    for repo in sorted(gated):
        files = gated[repo]
        if dry_run:
            line = (f"bookkeeping (d) would mail overseer: {repo} "
                    f"({len(files)} gated Draft(s))")
            log(line)
            out["planned"].append(line)
            continue
        bookkeeping_escalations.send_draft_digest_once(
            settings, seams, repo, files, now, log)

    # The pass's own summary: one line per repo that held a Draft row, so a
    # dry-run pass on the live workspace prints the per-repo counts the
    # acceptance asks for.
    for repo in sorted(counts):
        c = counts[repo]
        verb = "would-promote" if dry_run else "promoted"
        log(f"bookkeeping (d) {repo}: {verb}={c['promote']} "
            f"held={c['held']} escalate={c['escalate']}")
