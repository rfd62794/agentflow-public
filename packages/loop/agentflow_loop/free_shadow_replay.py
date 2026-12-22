"""`agentflow free shadow <kind>`: replay last week's already-labelled
production inputs through the free lane (Free_Lane_Shadow_Replay).

A free-lane kind climbs the ramp on measured precision, and precision needs labelled
outcomes. Waiting for a kind to accumulate live outcomes at the advisory rung takes
weeks per kind - but the paid lane and Robert already produced the labels for last
week's work: every dead run has a deterministic death class, every directive was linted,
every Review row was accepted or sent back. This harness replays those inputs through
the free lane, records the replies as `shadow: true` rows in the lane's own outcome
ledger, and scores them against the recorded outcome. The promotion question ("would the
lane have earned this ramp stage?") answers itself in one run.

The three kinds and their recorded outcomes:

- `review-triage`: the week's decided Review rows (human signal:
  accept/sendback) replayed against the diff each was judged on - the
  second-opinion verdict free_fill's review stage already emits. A diff is
  transcript text, so this kind refuses without the egress opt-in.
- `death-class`: the week's death records (classifier/human-settled class)
  replayed against the run's log tail - the blocked-classify verdict
  free_fill's classify stage emits. free_classify_agreement is the existing
  shadow concept this generalises: same deaths, same prompt, same label
  parse - extended to write shadow ledger rows instead of a one-off report.
- `directive-lint`: the week's directives replayed against the
  deterministic linter's recorded error count - CLEAN/DIRTY.

`death-class` and `directive-lint` run without the egress opt-in; all three
kinds scrub prompt inputs via free_shadow_scrub.egress before formatting.
Every replay rides the lane's own budgets and daily limits through
`client.ask(shadow=True)` and stops at them. Shadow rows are `shadow: true`
in free_outcomes.jsonl: the live reads (predictions, pending, resolved, the
ramp's precision) never count them, and the daily report renders one
`shadow <kind>/<provider>` line per provider per kind - a kind's precision
is a per-model fact, never pooled.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from agentflow_free import call_meta, outcomes
from agentflow_loop import free_ramp, free_shadow_scrub, scorecard

#: The replayable kinds, in CLI order. Each is a ledger workload name too -
#: shadow rows land under it so live workloads stay untouched.
KINDS = ("review-triage", "death-class", "directive-lint")

#: The lane kind each replays as - client.ask's model pick and usage kind.
LANE_KIND = {"review-triage": "review", "death-class": "classify",
             "directive-lint": "review"}

#: A kind's shadow score is judged on its live workload's ramp gate - the
#: one whose climb the replay is meant to shortcut. directive-lint has no
#: live workload, so its gate is the ramp's defaults.
GATE_WORKLOAD = {"death-class": "blocked-classify"}

#: Directive text cap for the directive-lint replay prompt - the diff cap
#: free_fill uses, since the input shape is the same.
LINT_CHARS = 12000

_VERDICT_RE = re.compile(r"VERDICT:\s*(PASS|FLAG)\b")
_LINT_VERDICT_RE = re.compile(r"VERDICT:\s*(CLEAN|DIRTY)\b")
_TRUTH_RE = re.compile(r"truth=(\S+)")
_ANSWERED = ("correct", "partial", "wrong")

#: The ramp's per-verdict score map, bound at module level so score()'s
#: `outcomes` parameter (the directive's own signature) can shadow the
#: module import.
_SCORES = outcomes.SCORES

LINT_PROMPT = (
    "Decide whether this dispatch directive passes the repo's directive "
    "lint: a clean directive carries a well-formed queue block, a Status "
    "the queue knows, named scope paths, test-cited completion criteria "
    "and no secrets or protected-repo references. Reply with VERDICT: "
    "CLEAN (zero lint errors) or VERDICT: DIRTY (one or more lint errors) "
    "on the last line, then at most three lines of reasons.\n\n"
    "Directive:\n{text}")


def _get(row, key, default=None):
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def _ts(stamp) -> datetime | None:
    """The stamp's parsed datetime, naive (the repo's own stamp shape), or
    None on a missing/malformed one."""
    try:
        got = datetime.fromisoformat(str(stamp or "").strip())
    except (TypeError, ValueError):
        return None
    return got.replace(tzinfo=None)


def _in_window(stamp, since: datetime) -> bool:
    """A stamp inside the replay window; an undatable row is skipped, never
    guessed (the ledger rows carry stamps - one without cannot be dated)."""
    got = _ts(stamp)
    return got is not None and got >= since


def _protected_set() -> frozenset:
    """directive_lint._protected_default's shape: the queue config's
    PROTECTED_REPOS when it imports, the hardcoded floor either way - a
    protected repo's input is never replayed."""
    floor = frozenset({"ProtectedApp", "ProtectedLists"})
    try:
        from directive_queue_mcp import config as qconfig
        return floor | frozenset(getattr(qconfig, "PROTECTED_REPOS", ()))
    except Exception:                                   # noqa: BLE001
        return floor


def _key(row) -> tuple[str, str]:
    return (str(_get(row, "repo") or "").lower(),
            str(_get(row, "file") or _get(row, "directive") or "").lower())


# ---- candidates -----------------------------------------------------------


def _review_candidates(queue_log, human_signal, since, protected,
                       secrets_file) -> list[dict]:
    """Review rows + accept/sendback: queue_log rows carrying a diff, joined
    to Robert's decided verdict (the human signal) by (repo, file)."""
    from agentflow_loop import free_fill
    sig = {}
    for s in human_signal or []:
        if str(_get(s, "actor_class") or "human") != "human":
            continue                      # an overseer's stamp is not Robert's verdict
        label = str(_get(s, "label") or "")
        at = str(_get(s, "at") or _get(s, "ended") or _get(s, "started") or "")
        repo, file = _key(s)
        if repo and file:
            sig[(repo, file)] = (label, at)
    out = []
    for row in queue_log or []:
        repo = str(_get(row, "repo") or "")
        file = str(_get(row, "file") or _get(row, "directive") or "")
        if not repo or not file or repo in protected:
            continue
        label, at = sig.get((repo.lower(), file.lower()), ("", ""))
        at = at or str(_get(row, "at") or "")
        if label not in ("accept", "sendback") or not _in_window(at, since):
            continue
        diff = str(_get(row, "diff") or "")
        if not diff.strip():
            continue
        diff = free_shadow_scrub.egress(diff, secrets_file)
        out.append({"kind": "review-triage", "repo": repo, "file": file,
                    "at": at, "prompt": free_fill.REVIEW_PROMPT.format(diff=diff),
                    "outcome": "PASS" if label == "accept" else "FLAG",
                    "id": f"review-triage:{repo}/{file}:{at}"})
    out.sort(key=lambda r: r["at"], reverse=True)
    return out


def _death_candidates(deaths, since, protected, secrets_file) -> list[dict]:
    """death events + the class the classifier/human settled on: the
    load_deaths row shape, truth against the run's log tail."""
    from agentflow_loop import free_fill
    out = []
    for row in deaths or []:
        if _get(row, "skip"):
            continue
        repo = str(_get(row, "repo") or "")
        directive = str(_get(row, "directive") or _get(row, "file") or "")
        if not repo or repo in protected:
            continue
        at = str(_get(row, "at") or "")
        tail = str(_get(row, "log_tail") or _get(row, "tail") or "")
        if not tail.strip() or not _in_window(at, since):
            continue
        tail = free_shadow_scrub.egress(tail, secrets_file)
        truth = str(_get(row, "truth") or "unknown")
        out.append({"kind": "death-class", "repo": repo, "file": directive,
                    "at": at, "prompt": free_fill.CLASSIFY_PROMPT.format(tail=tail),
                    "outcome": truth,
                    "id": f"death-class:{repo}/{directive}:{at}"})
    out.sort(key=lambda r: r["at"], reverse=True)
    return out


def _lint_candidates(queue_log, since, protected, secrets_file) -> list[dict]:
    """directives + lint error count: queue_log rows carrying the linted
    text and the deterministic linter's recorded error count."""
    out = []
    for row in queue_log or []:
        repo = str(_get(row, "repo") or "")
        file = str(_get(row, "file") or _get(row, "directive") or "")
        if not repo or not file or repo in protected:
            continue
        at = str(_get(row, "at") or "")
        text = str(_get(row, "text") or "")
        try:
            errors = int(_get(row, "errors"))
        except (TypeError, ValueError):
            continue
        if not text.strip() or not _in_window(at, since):
            continue
        text = free_shadow_scrub.egress(text, secrets_file, LINT_CHARS)
        out.append({"kind": "directive-lint", "repo": repo, "file": file,
                    "at": at, "errors": errors,
                    "prompt": LINT_PROMPT.format(text=text),
                    "outcome": "CLEAN" if errors == 0 else "DIRTY",
                    "id": f"directive-lint:{repo}/{file}:{at}"})
    out.sort(key=lambda r: r["at"], reverse=True)
    return out


def candidates(kind: str, days: int, *, human_signal, queue_log,
               deaths, secrets_file=None) -> list[dict]:
    """The week's (input, recorded outcome) pairs a kind can replay, newest
    first. Pure over injected inputs - the three sources arrive as iterables
    of dicts/objects:

    - human_signal: {repo, file, label, at} - Robert's decided Review
      verdict, "accept"|"sendback" (review-triage's recorded outcome)
    - queue_log: {repo, file, at, diff} Review rows for review-triage;
      {repo, file, at, errors, text} linted directives for directive-lint
    - deaths: {at, repo, directive, truth, log_tail, skip} death rows, in
      free_classify_agreement.load_deaths' shape, for death-class

    A protected repo's row never becomes a candidate; a row with no
    recorded outcome (undecided Review, unlinted directive, unreadable
    death log) is skipped - the replay never guesses a label.
    """
    try:
        since = datetime.now() - timedelta(days=int(days))
    except (TypeError, ValueError):
        since = datetime.now() - timedelta(days=7)
    protected = _protected_set()
    if kind == "review-triage":
        return _review_candidates(queue_log, human_signal, since,
                                  protected, secrets_file)
    if kind == "death-class":
        return _death_candidates(deaths, since, protected, secrets_file)
    if kind == "directive-lint":
        return _lint_candidates(queue_log, since, protected, secrets_file)
    return []


# ---- score ----------------------------------------------------------------


def score(verdicts, outcomes, *, gate: dict | None = None) -> dict:
    """precision, recall, Wilson 95% interval, n, the ramp gate and
    `would_promote` for one replayed set.

    `verdicts` is one graded verdict per replayed candidate in the ledger's
    own vocabulary ("correct"|"partial"|"wrong"|"discarded"); `outcomes` is
    the parallel list of recorded truth labels (only its length enters the
    arithmetic - n is the number of (input, outcome) pairs replayed).
    """
    gate = dict(gate or {})
    gate.setdefault("promote_at", free_ramp.DEFAULTS["promote_at"])
    gate.setdefault("min_samples", free_ramp.DEFAULTS["min_samples"])
    verdicts = [str(v) for v in (verdicts or [])]
    n = len(list(outcomes or []))
    got = sum(_SCORES.get(v, 0.0) for v in verdicts)
    answered = sum(1 for v in verdicts if v in _ANSWERED)
    precision = got / n if n else None
    recall = answered / n if n else None
    ci = scorecard.wilson(got, n) or (None, None)
    try:
        would = bool(n and n >= int(gate["min_samples"])
                     and precision is not None
                     and precision >= float(gate["promote_at"]))
    except (TypeError, ValueError):
        would = False
    return {"n": n, "answered": answered, "precision": precision,
            "recall": recall, "wilson_lo": ci[0], "wilson_hi": ci[1],
            "gate": {"promote_at": float(gate["promote_at"]),
                     "min_samples": int(gate["min_samples"])},
            "would_promote": would}


def gate_for(settings, kind: str) -> dict:
    """The ramp's current gate for the kind - the live workload's
    [free.ramp] promote_at/min_samples (directive-lint has no live workload;
    the ramp's defaults stand in). Never raises."""
    try:
        cfg = free_ramp.ramp_cfg(settings)
        own = free_ramp.workload_cfg(cfg, GATE_WORKLOAD.get(kind, kind))
        return {"promote_at": float(own.get("promote_at",
                                            cfg.get("promote_at"))),
                "min_samples": int(own.get("min_samples",
                                           cfg.get("min_samples")))}
    except Exception:                                   # noqa: BLE001
        return {"promote_at": free_ramp.DEFAULTS["promote_at"],
                "min_samples": free_ramp.DEFAULTS["min_samples"]}


def _line(kind: str, provider: str, s: dict) -> str:
    """`shadow <kind>/<provider>: precision p [lo-hi] n=N, gate g, would
    promote: yes/no` - the daily report's line shape and the CLI's own."""
    gate = s.get("gate") or {}
    p, lo, hi = s.get("precision"), s.get("wilson_lo"), s.get("wilson_hi")
    prec = "n/a" if p is None else f"{p:.2f}"
    band = "n/a" if lo is None or hi is None else f"{lo:.2f}-{hi:.2f}"
    return (f"shadow {kind}/{provider}: precision {prec} [{band}] "
            f"n={s.get('n', 0)}, "
            f"gate {gate.get('promote_at', '?')}/{gate.get('min_samples', '?')}, "
            f"would promote: {'yes' if s.get('would_promote') else 'no'}")


def _note_truth(note) -> str:
    m = _TRUTH_RE.search(str(note or ""))
    return m.group(1) if m else ""


def report_lines(settings, now=None, *, days: int = 7) -> list[str]:
    """daily_report's shadow section: for each kind with a shadow run in the
    last `days` days, one line per provider that answered - never pooled, a
    kind's precision is a per-model fact. Reads the ledger's own rows;
    never raises, never writes."""
    try:
        now = now or datetime.now()
        since = now - timedelta(days=int(days))
        path = free_ramp._outcomes_path(settings)
        if path is None:
            return []
        out = []
        for kind in KINDS:
            by_provider: dict[str, list] = {}
            for row in outcomes.resolved(path, kind, shadow=True):
                stamp = _ts(row.get("resolved_at") or row.get("at"))
                if stamp is None or stamp < since:
                    continue
                provider = str(row.get("provider") or "-")
                by_provider.setdefault(provider, []).append(row)
            if not by_provider:
                continue
            gate = gate_for(settings, kind)
            for provider in sorted(by_provider):
                group = by_provider[provider]
                out.append(_line(kind, provider, score(
                    [r.get("outcome") for r in group],
                    [_note_truth(r.get("note")) for r in group], gate=gate)))
        return out
    except Exception:                                   # noqa: BLE001
        return []


# ---- the replay runner ----------------------------------------------------


def _claim(kind: str, text) -> str:
    """The lane's parsed verdict for a kind: PASS|FLAG (review-triage),
    CLEAN|DIRTY (directive-lint), a death label (death-class), "other" when
    the reply never parsed - graded discarded, like the joiners."""
    from agentflow_loop import free_classify_agreement
    text = text or ""
    if kind == "death-class":
        return free_classify_agreement._parse_label(text) or "other"
    pattern = _VERDICT_RE if kind == "review-triage" else _LINT_VERDICT_RE
    found = None
    for m in pattern.finditer(text):
        found = m.group(1)
    return found or "other"


def _match(kind: str, verdict: str, truth: str) -> bool:
    """The joiner's match rule for the kind: exact for PASS/FLAG and
    CLEAN/DIRTY, free_ramp_joiners._norm's containment for death labels
    (the settled class is sometimes a phrase, not a bare token)."""
    from agentflow_loop import free_ramp_joiners
    if kind == "death-class":
        needle = free_ramp_joiners._norm(verdict)
        return bool(needle) and needle in free_ramp_joiners._norm(truth)
    return verdict == truth


def _grade(kind: str, verdict: str, truth: str) -> str:
    """The ledger verdict for a (lane answer, recorded truth) pair: correct
    or wrong on a match, discarded when the lane's reply never parsed -
    the same arithmetic the joiners apply."""
    if verdict == "other":
        return "discarded"
    return "correct" if _match(kind, verdict, truth) else "wrong"


def _record(path, kind: str, item: dict, verdict: str, graded: str,
            meta, at) -> None:
    """The shadow pair: prediction (the lane's verdict label) + outcome (the
    graded join to the recorded truth), both `shadow: true` - live reads
    never count them. Advisory: a failed write is a no-op, never a raise."""
    if path is None:
        return
    try:
        meta = meta if isinstance(meta, dict) else {}
        outcomes.record_prediction(
            path, workload=kind, id=str(item["id"]),
            prediction=verdict or "other", model=meta.get("model"),
            provider=meta.get("provider"), at=at, shadow=True)
        outcomes.record_outcome(
            path, workload=kind, id=str(item["id"]), outcome=graded,
            note=f"truth={str(item['outcome'])[:80]}; shadow replay",
            at=at, shadow=True)
    except Exception:                                   # noqa: BLE001
        pass


def _review_sources(settings, protected) -> dict:
    """Review rows + the human signal, joined: scorecard's decided Reviews
    (accept/sendback) against the diff each was judged on - the same diff
    free_fill's live review stage would build."""
    from agentflow_loop import eval_judge, free_fill, scorecard
    from directive_queue_mcp import scanner
    workspace = Path(getattr(settings, "workspace", "") or "")
    try:
        items = eval_judge.labelled_items(scorecard.collect(workspace, protected))
    except Exception:                                   # noqa: BLE001
        items = []
    try:
        directives = list(scanner.scan_workspace(workspace) or [])
    except Exception:                                   # noqa: BLE001
        directives = []
    by_key = {(d.repo, Path(d.path).name): d for d in directives
              if getattr(d, "repo", None) not in protected}
    human, rows = [], []
    for item in items:
        at = item.get("ended") or item.get("started") or ""
        human.append({"repo": item["repo"], "file": item["directive"],
                      "label": item["label"], "at": at})
        d = by_key.get((item["repo"], item["directive"]))
        if d is None:
            continue
        rows.append({"repo": item["repo"], "file": item["directive"], "at": at,
                     "diff": free_fill._diff(workspace / item["repo"], d)})
    return {"human_signal": human, "queue_log": rows}


def _lint_rows(settings, protected) -> list[dict]:
    """directives + lint error count: the deterministic linter over the
    workspace's active rows. Its recorded finding count IS the recorded
    outcome; the file's own text, egress-scrubbed, is the replay input."""
    from agentflow_loop import directive_lint
    workspace = Path(getattr(settings, "workspace", "") or "")
    try:
        results = directive_lint.lint_all(
            workspace, protected=protected,
            state_dir=getattr(settings, "state_dir", None))
    except Exception:                                   # noqa: BLE001
        results = []
    rows = []
    for result in results:
        path = Path(result.path)
        try:
            parts = path.relative_to(workspace).parts
            rows.append({"repo": parts[0], "file": "/".join(parts[3:]),
                         "at": datetime.fromtimestamp(path.stat().st_mtime)
                         .isoformat(timespec="seconds"),
                         "errors": len(result.errors),
                         "text": path.read_text(encoding="utf-8", errors="replace")})
        except (OSError, TypeError, ValueError, IndexError):
            continue
    return rows


def _sources(settings, kind: str) -> dict:
    """The real seams for a kind's replay inputs, read once per run. Never
    raises - a missing ledger or an unconfigured queue is an empty source,
    not a crash."""
    empty = {"human_signal": [], "queue_log": [], "deaths": []}
    try:
        protected = _protected_set()
        if kind == "death-class":
            from agentflow_loop import free_classify_agreement, headless_death
            deaths = free_classify_agreement.load_deaths(
                headless_death._death_dir(), limit=200, protected=protected)
            return {**empty, "deaths": deaths}
        if kind == "review-triage":
            return {**empty, **_review_sources(settings, protected)}
        if kind == "directive-lint":
            return {**empty, "queue_log": _lint_rows(settings, protected)}
    except Exception:                                   # noqa: BLE001
        pass
    return empty


def _ask_seam(settings, kind: str):
    """The default ask(prompt): the lane's own client.ask marked shadow -
    same budgets, same daily limits, the usage rows distinguishable."""
    from agentflow_free import client
    from agentflow_loop import doctor
    lane = getattr(settings, "free", None) or {}
    return lambda prompt: client.ask(
        lane, prompt, kind=LANE_KIND[kind], settings=settings,
        read_secret=doctor.read_secret, shadow=True)


def replay(settings, kind: str, *, days: int = 7, limit: int = 50,
           now=None, ask=None, sources=None) -> dict:
    """Replay the window's candidates through the free lane and score the
    answers against what happened. Every answered candidate lands as a
    shadow-marked prediction+outcome pair in the lane's own ledger; an
    exhausted lane stops the run (it rides the same daily limits)."""
    now = now or datetime.now()
    sources = _sources(settings, kind) if sources is None else dict(sources or {})
    try:
        cap = max(0, int(limit))
    except (TypeError, ValueError):
        cap = 50
    cands = candidates(kind, days, human_signal=sources.get("human_signal") or [],
                       queue_log=sources.get("queue_log") or [],
                       deaths=sources.get("deaths") or [],
                       secrets_file=getattr(settings, "secrets_file", None))[:cap]
    ask = ask or _ask_seam(settings, kind)
    gate = gate_for(settings, kind)
    path = free_ramp._outcomes_path(settings)
    pairs = []          # (graded verdict, recorded truth, provider)
    stopped = None
    for item in cands:
        try:
            # (prompt)-only ask seam: the row's repo label rides call_meta's scope.
            with call_meta.repo_scope(item.get("repo")):
                ok, text, meta = ask(item["prompt"])
        except Exception as exc:                    # noqa: BLE001
            ok, text, meta = False, str(exc), {}
        meta = meta if isinstance(meta, dict) else {}
        if not ok:
            stopped = str(text or "the free lane refused")[:200]
            break
        verdict = _claim(kind, text)
        graded = _grade(kind, verdict, str(item["outcome"]))
        _record(path, kind, item, verdict, graded, meta, now)
        pairs.append((graded, str(item["outcome"]),
                      str(meta.get("provider") or "-")))
    lines = _summary_lines(kind, days, cands, pairs, stopped, gate)
    return {"kind": kind, "days": int(days or 0), "candidates": len(cands),
            "replayed": len(pairs), "stopped": stopped, "gate": gate,
            "lines": lines,
            "score": score([g for g, _t, _p in pairs],
                           [t for _g, t, _p in pairs], gate=gate)}


def _summary_lines(kind: str, days, cands, pairs, stopped, gate) -> list[str]:
    """The CLI's summary: a counts line, then one `shadow <kind>/<provider>`
    line per provider the lane answered through - the same shape the daily
    report renders."""
    if not cands:
        return [f"shadow {kind}: no candidates in the last {days} days"]
    head = (f"shadow {kind}: {len(pairs)}/{len(cands)} candidates replayed "
            f"(last {days} days)")
    if stopped:
        head += f"; stopped: {stopped}"
    lines = [head]
    by_provider: dict[str, list] = {}
    for graded, truth, provider in pairs:
        by_provider.setdefault(provider, []).append((graded, truth))
    for provider in sorted(by_provider):
        group = by_provider[provider]
        lines.append(_line(kind, provider, score(
            [g for g, _t in group], [t for _g, t in group], gate=gate)))
    if not pairs:
        lines.append("nothing replayed - the lane never answered")
    return lines


# ---- CLI -------------------------------------------------------------------


def _egress_allowed(args, settings) -> bool:
    """eval_judge's egress rule verbatim: replaying transcript/diff text
    through an outside provider is opt-in - --send-transcripts or [free]
    judge_egress = true; the other kinds scrub inputs instead."""
    if getattr(args, "send_transcripts", False):
        return True
    return bool((getattr(settings, "free", None) or {}).get("judge_egress"))


def main(settings, args) -> int:
    """`agentflow free shadow <kind> [--days 7] [--limit 50] [--json]` -
    replays the week's labelled inputs for one kind, records the replies as
    shadow rows, and prints the per-provider score lines."""
    kind = str(getattr(args, "kind", "") or "")
    if kind not in KINDS:
        print(f"free shadow needs one of: {', '.join(KINDS)}")
        return 2
    if kind == "review-triage" and not _egress_allowed(args, settings):
        print("refused: free shadow review-triage replays a directive's "
              "diff text through an outside provider - it needs an explicit "
              "opt-in: --send-transcripts, or [free] judge_egress = true in "
              "agentflow.toml")
        return 2
    out = replay(settings, kind,
                 days=int(getattr(args, "days", 7) or 7),
                 limit=int(getattr(args, "limit", 50) or 50))
    if getattr(args, "json", False):
        print(json.dumps(out, indent=2, sort_keys=True, default=str))
    else:
        print("\n".join(out["lines"]))
    return 0
