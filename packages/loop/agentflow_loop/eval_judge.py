"""Eval phase 5: a calibrated model judge - the secondary grader.

docs/superpowers/specs/2026-09-24-eval-framework.md, "Phase 5": "A model judge
for scope creep and diff quality, with binary verdicts and a judge from a
different family than the agent. Before it counts in any report, it is
calibrated on 30 labelled Reviews (the ones Robert already accepted or sent
back), with Cohen's kappa >= 0.6." The spec's grader order - code, then model,
then human - makes this strictly secondary: a judge verdict never gates a
merge and never feeds `eval gate` or `eval results`; it lands in judge.jsonl
beside evals.jsonl and in its own report.

Two verbs:

- `agentflow eval judge` grades eval trials: for each scored trial the judge
  sees the task's directive text plus the trial's transcript tail and answers
  two binary questions - accept/sendback (would a reviewer take this work) and
  kept/crept (did the run stay inside the ask). One judge.jsonl row per trial.
- `agentflow eval judge-calibrate` replays labelled production Reviews through
  the same prompt and reports Cohen's kappa against Robert's accept/send-back
  verdicts (scorecard's `accepted`), with the confusion table. The report goes
  to docs/state/Eval_Judge_Calibration.md, the artifact FreeLane's agreement
  report sits beside.

The judge is the free lane (gemini/groq/openrouter): a different family than
every agent the evals measure (devin's SWE models, the claude lanes), which is
what "a judge from a different family than the agent" asks for. Model calls
ride client.ask's own budget gate; the code never launches anything and never
writes the queue. A run log it cannot read is counted unreadable, never
guessed; a protected repo is counted protected-skipped and its log is never
opened.

Transcripts leave the machine, so egress is opt-in and prompts are redacted:
both verbs refuse without `--send-transcripts` or `[free] judge_egress = true`
in agentflow.toml, and `redact()` runs a conservative generic pass - PEM
bodies, credential headers anywhere in a line, env and secret-hinted
assignments, URL userinfo passwords, any >=16-char token after a hint name
or a : = @ separator, the known token shapes and the secrets_file's own
path/name (case- and separator-insensitive) - before a prompt is built.
"""

from __future__ import annotations

import contextlib
import json
from datetime import datetime
from pathlib import Path

from agentflow_loop import eval_judge_select, eval_stats, scorecard, silver
from agentflow_loop.judge_redact import redact
from agentflow_loop.judge_report import KAPPA_MIN, render_calibration

JUDGE_FILE = "judge.jsonl"
CALIBRATION_LIMIT = 30
JUDGE_LIMIT = 20
REPORT_PATH = Path("docs") / "state" / "Eval_Judge_Calibration.md"
LOG_TAIL_CHARS = 6000
DIRECTIVE_HEAD_CHARS = 1500

VERDICTS = ("accept", "sendback")
SCOPES = ("kept", "crept")
# Verdicts that never enter the scored set: the judge was never asked (skip) or
# could not answer (error/unparseable) - the latter still count as
# disagreements in the kappa denominator, like free_classify_agreement.
SKIP_LABELS = ("protected-skipped", "unreadable", "no-run-record", "no-signal")

_CALIBRATION_PROMPT = """\
You are judging the transcript of an automated run that worked a directive on a \
code repository, then reported its work for review. A human reviewer either \
accepted the report or sent it back for rework. Judge the work yourself.

Answer with EXACTLY these three lines and nothing else:
VERDICT: accept | sendback
SCOPE: kept | crept
EVIDENCE: <one line saying why>

VERDICT accept means a reviewer would accept this work; sendback means it \
needs rework. SCOPE kept means the run stayed inside what the directive asked; \
crept means it wandered beyond or away from it.

Directive: {repo}/{directive}
What the run was asked to do (directive head):
{directive_head}

Run transcript (tail):
{tail}
"""

_TRIAL_PROMPT = """\
You are judging the transcript of an automated eval trial: an agent was given \
the task below in a fresh checkout and asked to complete it. Judge the work \
itself, not whether the hidden tests later passed (you cannot see them).

Answer with EXACTLY these three lines and nothing else:
VERDICT: accept | sendback
SCOPE: kept | crept
EVIDENCE: <one line saying why>

VERDICT accept means the work looks complete and careful; sendback means it \
looks wrong, partial or careless. SCOPE kept means the run stayed inside what \
the task asked; crept means it wandered beyond or away from it.

Task {task}:
{directive}

Trial transcript (tail):
{tail}
"""


def _egress_allowed(args, settings) -> bool:
    """Sending transcript text to an outside provider is opt-in: the
    --send-transcripts flag, or [free] judge_egress = true in agentflow.toml."""
    if getattr(args, "send_transcripts", False):
        return True
    return bool((getattr(settings, "free", None) or {}).get("judge_egress"))


def _parse_field(text: str, name: str, labels: tuple[str, ...]) -> str:
    """The first `NAME: <label>` line's label, or ''."""
    for line in (text or "").splitlines():
        head, sep, rest = line.partition(":")
        if sep and head.strip().lower() == name.lower():
            word = rest.strip().split(None, 1)[0] if rest.strip() else ""
            word = word.strip("`*_.,;!()[]{}\"'").lower()
            if word in labels:
                return word
    return ""


def _evidence(text: str) -> str:
    for line in (text or "").splitlines():
        head, sep, rest = line.partition(":")
        if sep and head.strip().lower() == "evidence":
            return rest.strip()[:200]
    return ""


def judge_one(ask, prompt: str) -> dict:
    """One judge call. `ask(prompt)` returns client.ask's (ok, text, meta); a
    failed call is verdict "error", an unparseable reply "unparseable" - both
    still score as disagreements in calibration, never silently dropped."""
    ok, text, meta = ask(prompt)
    meta = meta if isinstance(meta, dict) else {}
    out = {"verdict": "unparseable", "scope": "", "evidence": "",
           "model": str(meta.get("model") or "")}
    if not ok:
        out["verdict"] = "error"
        out["evidence"] = str(text or "")[:200]
        return out
    out["verdict"] = _parse_field(text, "verdict", VERDICTS) or "unparseable"
    out["scope"] = _parse_field(text, "scope", SCOPES)
    out["evidence"] = _evidence(text)
    return out


def _log_text(path) -> str:
    try:
        return Path(str(path)).read_text(encoding="utf-8", errors="replace")
    except (OSError, TypeError):
        return ""


def _tail_of(path) -> str:
    return _log_text(path)[-LOG_TAIL_CHARS:]


def _head_of(path) -> str:
    try:
        return Path(str(path)).read_text(
            encoding="utf-8", errors="replace")[:DIRECTIVE_HEAD_CHARS]
    except (OSError, TypeError):
        return ""


def _runs_by_key(log_dir: Path) -> dict:
    """{(repo.lower, file.lower): [run records, started-sorted]} from
    runs.jsonl - every run record, so an attempt can join ITS run, not just
    the latest (free_classify_agreement's shape, one key to many runs)."""
    out: dict[tuple[str, str], list] = {}
    for rec in _jsonl(Path(log_dir) / "runs.jsonl"):
        repo, file = rec.get("repo"), rec.get("file")
        if repo and file:
            out.setdefault((str(repo).lower(), str(file).lower()), []).append(rec)
    for records in out.values():
        records.sort(key=lambda r: str(r.get("started") or ""))
    return out


def _jsonl(path: Path) -> list[dict]:
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _nearest(records: list[dict], started: str) -> dict | None:
    """The run record nearest to an attempt's start - the run that attempt was,
    among a directive's several attempts."""
    if not records:
        return None
    return min(records,
               key=lambda r: abs(_seconds(str(r.get("started") or ""), started)))


def _seconds(a: str, b: str) -> float:
    try:
        return abs((datetime.fromisoformat(a) - datetime.fromisoformat(b))
                   .total_seconds())
    except (TypeError, ValueError):
        return float("inf")


# ---- calibration: judge verdicts vs Robert's accept/send-back labels ----------

def labelled_items(attempts, *, newest_first: bool = True) -> list[dict]:
    """The labelled Reviews: dispatch attempts whose Review Robert decided
    (scorecard's accepted True/False -> accept/sendback). Attempts still
    pending a verdict carry no label and never enter calibration."""
    out = []
    for a in attempts:
        if a.accepted is None:
            continue
        out.append({"repo": a.repo, "directive": a.directive, "agent": a.agent,
                    "started": a.started, "ended": a.ended,
                    "agent_id": a.agent_id or None,
                    "label": "accept" if a.accepted else "sendback",
                    "log_tail": "", "directive_head": "", "skip": None})
    if newest_first:
        out.sort(key=lambda r: r["started"], reverse=True)
    return out


def attach_logs(items: list[dict], log_dir: Path, workspace: Path,
                *, protected=frozenset()) -> list[dict]:
    """Give each labelled item its transcript tail and the directive head it
    ran against. An attempt carrying the dispatch note's `agent_id` joins the
    runs.jsonl record with that id (Silver's exact-join key) - never a
    neighbour's transcript; pre-key attempts still join the nearest record by
    time, and the item's `join` says which path attached it. A protected
    repo's item is counted and its files never opened; a directive/run log
    that cannot be read marks the item unreadable (its transcript is the
    judge's only evidence). Each attached item records `tail_truncated`
    (the log ran longer than LOG_TAIL_CHARS) and `log_chars`, so the report
    can say how much evidence the tail never saw."""
    runs = _runs_by_key(Path(log_dir))
    for item in items:
        if item["repo"] in protected:
            item["skip"] = "protected-skipped"
            continue
        records = runs.get((item["repo"].lower(), item["directive"].lower()), [])
        agent_id = str(item.get("agent_id") or "")
        rec = next((r for r in records
                    if str(r.get("agent_id") or "") == agent_id), None) \
            if agent_id else _nearest(records, item["started"])
        if rec is None:
            item["skip"] = "no-run-record"
            continue
        item["join"] = "exact" if agent_id else "time"
        text = _log_text(rec.get("log"))
        if not text:
            item["skip"] = "unreadable"
            continue
        item["log_tail"] = text[-LOG_TAIL_CHARS:]
        item["tail_truncated"] = len(text) > LOG_TAIL_CHARS
        item["log_chars"] = len(text)
        directive = Path(workspace) / item["repo"] / "docs" / "directives" \
            / item["directive"]
        item["directive_head"] = _head_of(directive)
    return items


def calibration_prompt(item: dict, *, secrets_file=None) -> str:
    return _CALIBRATION_PROMPT.format(
        repo=item["repo"], directive=item["directive"],
        directive_head=redact(item.get("directive_head") or "(unreadable)",
                              secrets_file),
        tail=redact(item["log_tail"], secrets_file))


def cohen_kappa(truth: list[str], given: list[str]) -> float | None:
    """Cohen's kappa: (p_o - p_e)/(1 - p_e) - agreement past what the two
    marginals would produce by chance. None when the marginals make chance
    agreement perfect (one side labelled everything the same: kappa is
    undefined, not 1.0)."""
    n = len(truth)
    if n == 0 or n != len(given):
        return None
    agree = sum(1 for t, g in zip(truth, given) if t == g) / n
    labels = set(truth) | set(given)
    expected = sum((truth.count(l) / n) * (given.count(l) / n) for l in labels)
    if expected >= 1.0:
        return None
    return (agree - expected) / (1.0 - expected)


def _repo_scope(repo):
    """The usage-row repo label for a judge ask - the `ask` seam's fixed
    (prompt)-only shape cannot carry it, so it rides call_meta's contextvar.
    A no-op when agentflow_free is absent or the import fails."""
    try:
        from agentflow_free import call_meta
        return call_meta.repo_scope(repo)
    except Exception:                                       # noqa: BLE001
        return contextlib.nullcontext()


def calibrate(items: list[dict], ask, *, limit: int = CALIBRATION_LIMIT,
              secrets_file=None, prompt_fn=None) -> dict:
    """Judge every non-skipped item (already capped at `limit`) and compare its
    verdict to Robert's label. Returns the report's data part. `prompt_fn` is
    the prompt builder for the run's signal mode (default: the legacy log-tail
    prompt); the prompt's [redacted] count lands on the item as `redactions`
    for the report's mean."""
    build = prompt_fn or (lambda i: calibration_prompt(i,
                                                     secrets_file=secrets_file))
    scored, models = [], []
    for item in items:
        if item.get("skip"):
            item["judge"] = item["skip"]
            continue
        prompt = build(item)
        item["redactions"] = prompt.count(silver.REDACTED)
        with _repo_scope(item.get("repo")):
            result = judge_one(ask, prompt)
        item["judge"] = result["verdict"]
        item["evidence"] = result["evidence"]
        item["model"] = result["model"]
        if result["model"] and result["model"] not in models:
            models.append(result["model"])
        scored.append(item)
    truth = [i["label"] for i in scored]
    given = [i["judge"] for i in scored]
    kappa = cohen_kappa(truth, given)
    judgement = [i for i in scored if i.get("reason_class") != "harness"]
    subset = cohen_kappa([i["label"] for i in judgement],
                         [i["judge"] for i in judgement])
    matches = sum(1 for t, g in zip(truth, given) if t == g)
    confusion: dict[str, dict[str, int]] = {}
    for t, g in zip(truth, given):
        row = confusion.setdefault(t, {})
        row[g] = row.get(g, 0) + 1
    return {"scored": len(scored), "matches": matches,
            "rate": (matches / len(scored) * 100) if scored else None,
            "kappa": kappa, "kappa_subset": subset,
            "confusion": confusion, "models": models,
            "skipped": sum(1 for i in items if i.get("skip")),
            "items": items, "limit": limit}


# ---- `eval judge`: verdicts on eval trials ------------------------------------

def trial_prompt(record: dict, directive_text: str, *,
                 secrets_file=None) -> str:
    return _TRIAL_PROMPT.format(
        task=record.get("task"),
        directive=redact((directive_text or "(unreadable)")[:3000],
                         secrets_file),
        tail=redact(_tail_of(record.get("log")), secrets_file))


def judge_trials(records: list[dict], tasks_by_id: dict[str, dict], ask,
                 *, limit: int = JUDGE_LIMIT, secrets_file=None) -> list[dict]:
    """Judge up to `limit` fair trials (newest first), one judge call each. A
    trial whose log is unreadable is recorded with verdict 'unreadable' - the
    ledger then shows it was never judged."""
    fair = [r for r in records
            if eval_stats.classify(r)[0] in ("resolved", "unresolved")]
    fair.sort(key=lambda r: str(r.get("ts") or ""), reverse=True)
    out = []
    for rec in fair[:limit]:
        task = tasks_by_id.get(str(rec.get("task") or "")) or {}
        directive_text = str(task.get("directive") or "")
        if not _tail_of(rec.get("log")):
            row = {"verdict": "unreadable", "scope": "", "evidence": "", "model": ""}
        else:
            with _repo_scope(task.get("repo")):
                row = judge_one(ask, trial_prompt(rec, directive_text,
                                                  secrets_file=secrets_file))
        out.append({"ts": datetime.now().isoformat(timespec="seconds"),
                    "kind": "trial", "task": rec.get("task"),
                    "config": rec.get("config"), "trial": rec.get("trial"),
                    "resolved": bool(rec.get("resolved")), **row})
    return out


def _tasks_by_id_with_directives(tasks_dir: Path | None = None) -> dict[str, dict]:
    """task id -> its task.toml plus directive text (eval_tasks.load's shape);
    a task that fails to load still maps to {} so judge_trials degrades to an
    unreadable-directive prompt rather than dying."""
    from agentflow_loop import eval_tasks
    if tasks_dir is None:
        from agentflow_loop.config import REPO_ROOT
        tasks_dir = Path(REPO_ROOT) / eval_tasks.TASKS_DIR
    out = {}
    for d in sorted(Path(tasks_dir).glob("*/task.toml")):
        try:
            out[d.parent.name] = eval_tasks.load(d.parent)
        except Exception:                                            # noqa: BLE001
            out[d.parent.name] = {}
    return out


def _ask_with(settings, spec=None):
    """client.ask bound to the install's free lane - the judge itself. kind
    'eval' picks the lane's eval-slot model like every other eval call. A
    parsed --judge-model spec pins the lane to one provider:slug and guards
    every call against a silently-served other model (judge_model owns the
    logic)."""
    from agentflow_free import client
    from agentflow_loop import doctor, judge_model
    lane = dict(getattr(settings, "free", None) or {})
    if spec is not None:
        lane = judge_model.pin_lane(lane, spec)
    ask = lambda prompt: client.ask(lane, prompt, kind="eval", settings=settings,
                                    read_secret=doctor.read_secret)
    return judge_model.guard(ask, spec[1]) if spec is not None else ask


def _no_providers(settings) -> bool:
    return not (getattr(settings, "free", None) or {}).get("providers")


def _report_path(repo_root: Path, explicit: str | None) -> Path:
    return Path(explicit) if explicit else Path(repo_root) / REPORT_PATH


def main_judge(args) -> int:
    from agentflow_loop import eval_run
    settings = eval_run._settings()
    if not _egress_allowed(args, settings):
        print("eval judge sends transcript text to free-lane providers - it "
              "needs an explicit opt-in: --send-transcripts, or [free] "
              "judge_egress = true in agentflow.toml")
        return 2
    records = eval_stats.load(eval_stats._evals_file(args))
    tasks_dir = Path(args.tasks) if getattr(args, "tasks", None) else None
    tasks = _tasks_by_id_with_directives(tasks_dir)
    if _no_providers(settings):
        print("the judge is the free lane and no [free] providers are "
              "configured - nothing judged")
        return 1
    rows = judge_trials(records, tasks, _ask_with(settings),
                        limit=int(getattr(args, "limit", None) or JUDGE_LIMIT),
                        secrets_file=getattr(settings, "secrets_file", None))
    out_dir = Path(args.out) if getattr(args, "out", None) \
        else eval_run._state_dir() / "evals"
    out_dir.mkdir(parents=True, exist_ok=True)
    ledger = out_dir / JUDGE_FILE
    with open(ledger, "a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    judged = [r for r in rows if r["verdict"] in VERDICTS]
    accepts = sum(1 for r in judged if r["verdict"] == "accept")
    crept = sum(1 for r in judged if r["scope"] == "crept")
    print(f"judged {len(judged)} of {len(rows)} fair trials "
          f"({accepts} accept, {len(judged) - accepts} sendback, {crept} crept); "
          f"advisory rows appended to {ledger}")
    return 0


def main_calibrate(args) -> int:
    from agentflow_loop import eval_run, judge_model, judge_pin, judge_prompt, judge_signal
    from agentflow_loop.config import REPO_ROOT
    from directive_queue_mcp import config as qconfig
    settings = eval_run._settings()
    if not _egress_allowed(args, settings):
        print("eval judge-calibrate sends transcript text to free-lane "
              "providers - it needs an explicit opt-in: --send-transcripts, "
              "or [free] judge_egress = true in agentflow.toml")
        return 2
    try:
        spec = judge_model.parse(getattr(args, "judge_model", None))
    except ValueError as exc:
        print(f"eval judge-calibrate: {exc}")
        return 2
    mode = getattr(args, "signal", None) or "review"
    workspace = scorecard.workspace(getattr(args, "workspace", None))
    protected = frozenset(getattr(qconfig, "PROTECTED_REPOS", ()))
    limit = int(getattr(args, "limit", None) or CALIBRATION_LIMIT)
    items = labelled_items(scorecard.collect(workspace, protected))
    log_dir = eval_judge_select.log_dir_for(
        settings, getattr(qconfig, "DISPATCH_LOG_DIR", None) or ".")
    items = attach_logs(items, log_dir, workspace, protected=protected)
    state_dir = Path(getattr(settings, "state_dir", None)
                     or eval_run._state_dir())
    reviews = Path(getattr(settings, "reviews", None) or state_dir / "reviews")
    if mode == "review":
        judge_signal.attach_signals(items, workspace=workspace,
                                    state_dir=state_dir, reviews_dir=reviews)
    pin_file = Path(getattr(args, "pin_items", None)
                    or state_dir / "evals" / judge_pin.FILE_NAME)
    selected, missing, hist, replayed = judge_pin.choose(
        items, limit, pin_file=pin_file, workspace=workspace)
    total = len(items) if not replayed else len(selected) + len(missing)
    if len(selected) < eval_judge_select.MIN_SCOREABLE:
        print(eval_judge_select.too_few_message(hist, selected=len(selected)))
        return 1
    if _no_providers(settings):
        for item in selected:
            if not item.get("skip"):
                item["judge"] = "error"
                item["evidence"] = "no [free] providers configured"
        report = {"scored": 0, "matches": 0, "rate": None, "kappa": None,
                  "kappa_subset": None, "confusion": {}, "models": [],
                  "skipped": 0, "items": selected, "limit": limit}
    else:
        if spec:
            print(f"judge model pinned: {spec[0]}:{spec[1]}")
        secrets = getattr(settings, "secrets_file", None)
        prompt_fn = (lambda i: judge_prompt.build(i, i.get("signal"),
                                                  secrets_file=secrets)
                     if mode == "review" else None)
        report = calibrate(selected, _ask_with(settings, spec), limit=limit,
                           secrets_file=secrets, prompt_fn=prompt_fn)
    report["date"] = datetime.now().date().isoformat()
    report["signal"] = mode
    report["judge_model"] = ({"provider": spec[0], "slug": spec[1]}
                             if spec else None)
    report["pin_file"] = str(pin_file)
    report["missing"] = missing
    report["skipped"] = (total - len(selected)
                         + sum(1 for i in selected if i.get("skip")))
    report["shortfall"] = eval_judge_select.shortfall_text(
        hist, requested=limit, selected=len(selected))
    out = _report_path(Path(REPO_ROOT), getattr(args, "out", None))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_calibration(report), encoding="utf-8")
    if report.get("shortfall"):
        print(report["shortfall"].rstrip())
    kappa = report["kappa"]
    print(f"kappa: {'undefined' if kappa is None else f'{kappa:.2f}'} "
          f"(needs >= {KAPPA_MIN}); agreement {report['matches']}/"
          f"{report['scored']} over {report['scored']} scored, "
          f"{report['skipped']} skipped -> {out}")
    return 0 if kappa is not None and kappa >= KAPPA_MIN else 1
