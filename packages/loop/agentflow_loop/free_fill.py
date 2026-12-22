"""The loop's seams for agentflow_free.scheduler.daily_fill (Smart Inventory §3.4).

`flow` calls run() once per pass when `[free] providers` is configured. The
fill's order is the directive's: the existing specialist pass first, then
second opinions on Review diffs, death-cause classification, draft PR text,
and only then eval sweeps - which run as detached `agentflow eval run`
workers (the Eval_Harness_Adapter path) so the beat never blocks on a trial.

Everything the fill produces is advisory: notes under
`<state_dir>/free/served/` and scorecard counts. Nothing here writes a queue
status, a branch or a merge.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import doctor, specialists, tick
from agentflow_loop.config import REPO_ROOT

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

TAIL_CHARS = 3000
DIFF_CHARS = 12000

#: Bounds on the adapter eval sweep - the lane fills spare quota; aider calls
#: providers outside this client's gate, so the sweep stays small per day.
EVAL_MODEL_CAP = 3
EVAL_TASK_CAP = 8

REVIEW_PROMPT = (
    "Second opinion on a dispatched change. Read the diff and reply with "
    "VERDICT: PASS or VERDICT: FLAG on the first line, then one line of "
    "reasoning. Advisory - a human review already exists.\n\nDiff:\n{diff}")

CLASSIFY_PROMPT = (
    "Classify this dead agent run's log tail into exactly one label:\n"
    "refused_confirmation | daily_quota | precheck_timeout | "
    "sandbox_denied_merge | prepush_hook_death | stale_tracking_branch | "
    "stale_base_conflict | uncommitted_at_death | unknown\n"
    "Reply with the label, then one line of evidence.\n\nLog tail:\n{tail}")

DRAFT_PROMPT = (
    "Draft a PR title and a three-bullet body for this change diff. Reply "
    "with `TITLE: ...` then the bullets. Advisory text for a human to paste, "
    "not something that is ever committed.\n\nDiff:\n{diff}")


def _git(repo_dir, *args) -> tuple:
    result = subprocess.run(
        ["git", "-C", str(repo_dir), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
        creationflags=_NO_WINDOW)
    return result.returncode, result.stdout or ""


def _directives(settings) -> list:
    from directive_queue_mcp import scanner
    return [d for d in scanner.scan_workspace(settings.workspace)
            if getattr(d, "repo", None) not in (settings.protected or frozenset())]


def _label(d) -> str:
    return (getattr(d, "queue_label", "") or "").strip()


def _diff(repo_dir, d) -> str:
    """base_commit...branch, else origin/<base_branch>...branch, else HEAD~."""
    branch = getattr(d, "branch", None) or ""
    if not branch:
        return ""
    refs = []
    if getattr(d, "base_commit", None):
        refs.append(f"{d.base_commit}...{branch}")
    base = getattr(d, "base_branch", None) or "main"
    refs += [f"origin/{base}...{branch}", f"{base}...{branch}"]
    for ref in refs:
        code, out = _git(repo_dir, "diff", ref)
        if code == 0 and out.strip():
            return out[:DIFF_CHARS]
    return ""


def _head_sha(d) -> str | None:
    """The queue block's recorded Head commit - the sha a review-triage
    prediction keys on and the verify lane's report cache shares."""
    try:
        from directive_queue_mcp import queue_block
        state = queue_block.parse(
            d.path.read_text(encoding="utf-8", errors="replace"))
        return getattr(state, "head_commit", None) or None
    except Exception:                                   # noqa: BLE001
        return None


def _review_items(settings, directives) -> list:
    """Stage 2: one second-opinion item per Review directive with a diff.
    Items carry the review-triage workload tag so the fill's store seam writes
    their verdict as a prediction row the ramp later joins."""
    out = []
    for d in directives:
        if _label(d) != "Review":
            continue
        diff = _diff(Path(settings.workspace) / d.repo, d)
        if not diff:
            continue
        branch = getattr(d, "branch", None) or ""
        qname = getattr(d, "queue_name", "") or d.path.name
        item = {"key": f"review:{d.repo}/{qname}:{branch}",
                "kind": "review", "repo": d.repo, "file": qname,
                "prompt": REVIEW_PROMPT.format(diff=diff)}
        sha = _head_sha(d)
        if sha:
            item["key"] = f"{item['key']}@{sha[:12]}"
            item.update({"sha": sha, "workload": "review-triage",
                         "id": f"review-triage:{d.repo}/{qname}:{sha}"})
        out.append(item)
    return out


def _classify_items(settings, now, directives) -> list:
    """Stage 3: a death-cause label per dead run's log tail (the deterministic
    signatures already cover the common cases - this is the advisory second
    reader for the ones the table does not know)."""
    from directive_queue_mcp import runner
    try:
        runs = runner.last_runs()
    except Exception:                                   # noqa: BLE001
        runs = {}
    spec_seams = specialists.default_seams(settings, now)
    dead, _ = specialists._candidates(directives, runs, {}, spec_seams)
    out = []
    for repo, file, key, log in dead:
        tail = spec_seams.read_tail(log) if log else ""
        item_key = key.replace("summarize:", "classify:", 1)
        out.append({"key": item_key, "kind": "classify", "repo": repo,
                    "file": file, "workload": "blocked-classify",
                    "id": item_key.replace("classify:", "blocked-classify:", 1),
                    "prompt": CLASSIFY_PROMPT.format(tail=tail)})
    return out


def _draft_items(settings, directives) -> list:
    """Stage 4: a PR-description draft for Review/salvage branches."""
    out = []
    for d in directives:
        if _label(d) not in ("Review", "merge-ready"):
            continue
        diff = _diff(Path(settings.workspace) / d.repo, d)
        if not diff:
            continue
        branch = getattr(d, "branch", None) or ""
        qname = getattr(d, "queue_name", "") or d.path.name
        out.append({"key": f"draft:{d.repo}/{qname}:{branch}",
                    "kind": "draft", "repo": d.repo, "file": qname,
                    "prompt": DRAFT_PROMPT.format(diff=diff)})
    return out


def _eval_candidates(settings) -> list:
    """The aider-ready model names evals could run under, before the free-lane
    filter: [free] code_models first, else the install's configured
    [free.models] slugs mapped to aider's provider-prefixed form - one
    `<provider>/<slug>` per [free] providers entry. The inventory's per-kind
    pick is deliberately NOT a source: a pick can drift onto a model the free
    tier does not include (the doctor finding that named
    gemini/gemini-pro-latest was that drift; the guard stays, the cause is
    removed)."""
    lane = getattr(settings, "free", None) or {}
    models = [str(m) for m in (lane.get("code_models") or []) if str(m).strip()]
    if models:
        return models[:EVAL_MODEL_CAP]
    try:
        from agentflow_free import inventory
    except Exception:                                   # noqa: BLE001
        return []
    providers = lane.get("providers") or []
    if isinstance(providers, str):
        providers = [providers]
    models_cfg = lane.get("models") or {}
    out = []
    for provider in providers:
        slug = inventory.configured_model(models_cfg, str(provider), "review")
        if slug:
            out.append(f"{provider}/{slug}")
    return out[:EVAL_MODEL_CAP]


def _eval_models(settings) -> list:
    """_eval_candidates minus every model the free lane refuses - a paid slug
    never reaches an `eval run --config aider:<model>` spawn (2026-09-29: the
    sweep respawned aider:gemini/gemini-pro-latest - paid-only - all evening).
    eval_run is imported lazily: free_fill's module already sits inside the
    doctor import graph, and eval_run pulls the harness's own graph."""
    from agentflow_loop import eval_run
    return [m for m in _eval_candidates(settings)
            if eval_run.check_free_model(settings, m) is None]


def _eval_items(settings) -> list:
    """Stage 5: (task, model) pairs over docs/evals/tasks - the sweep that
    absorbs quota once real work is served."""
    try:
        from agentflow_loop import eval_tasks
    except Exception:                                   # noqa: BLE001
        return []
    tasks_dir = Path(REPO_ROOT) / eval_tasks.TASKS_DIR
    models = _eval_models(settings)
    if not models:
        return []
    out = []
    for task_dir in sorted(tasks_dir.glob("*/task.toml")):
        try:
            task = eval_tasks.load(task_dir.parent)
            reference = (task_dir.parent / "reference.patch").read_text(encoding="utf-8")
        except Exception:                               # noqa: BLE001
            continue
        for model in models:
            out.append({"key": f"eval:{task['id']}|{model}", "task": task["id"],
                        "repo": task.get("repo"), "model": model, "kind": "eval",
                        "directive": task.get("directive") or "",
                        "reference": reference})
    return out


def _eval_sweep(settings, items) -> set:
    """The adapter path: one detached `agentflow eval run --config aider:<model>`
    per model per pass, covering that model's pending tasks. eval_run's own
    recorded() dedups trials, so the same (task, model) never runs twice.
    Returns the served item keys (the launched ones)."""
    from agentflow_loop import levels
    lane = getattr(settings, "free", None) or {}
    aider = shutil.which(str(lane.get("aider_bin") or "aider"))
    launched = set()
    if not aider:
        return launched
    by_model: dict[str, list] = {}
    for item in items:
        by_model.setdefault(str(item.get("model") or ""), []).append(item)
    for model in sorted(by_model)[:EVAL_MODEL_CAP]:
        if not model:
            continue
        group = by_model[model][:EVAL_TASK_CAP]
        args = ["eval", "run", "--config", f"aider:{model}", "--k", "1"]
        for item in group:
            args += ["--task", str(item["task"])]
        try:
            levels._spawn_tick(tuple(args))
        except Exception:                               # noqa: BLE001
            continue
        launched.update(str(i["key"]) for i in group)
    return launched


def items_for(settings, now, stage: str) -> list:
    try:
        directives = _directives(settings)
    except Exception:                                   # noqa: BLE001
        return []
    if stage == "specialists":
        # The existing pass is a callable seam, not items - see run().
        return []
    if stage == "reviews":
        items = _review_items(settings, directives)
        try:
            from agentflow_loop import free_shadow_review
            items += free_shadow_review.items(
                settings, directives, label_of=_label,
                diff_of=lambda d: _diff(Path(settings.workspace) / d.repo, d),
                head_sha_of=_head_sha)
        except Exception:                               # noqa: BLE001
            pass
        try:
            from agentflow_loop import free_shadow_variant
            items += free_shadow_variant.items(
                settings, directives, label_of=_label,
                diff_of=lambda d: _diff(Path(settings.workspace) / d.repo, d),
                head_sha_of=_head_sha,
                criteria_of=free_shadow_variant.criteria_of)
        except Exception:                               # noqa: BLE001
            pass
        return items
    if stage == "classify":
        return _classify_items(settings, now, directives)
    if stage == "drafts":
        items = _draft_items(settings, directives)
        try:
            from agentflow_loop import free_ramp_emit
            items += free_ramp_emit.skeletal_items(settings, now, directives)
            items += free_ramp_emit.digest_items(settings, now)
        except Exception:                               # noqa: BLE001
            pass
        return items
    if stage == "evals":
        return _eval_items(settings)
    return []


#: The pulse keeps the inventory fresh (§3.1: once a day, plus on demand via
#: `agentflow free inventory --refresh`). A provider list fetch gets this many
#: seconds, not the chat client's full timeout - a dead provider must not stall
#: a flow beat for a minute each.
REFRESH_TIMEOUT_S = 15


def _refresh_due(settings, now: datetime) -> bool:
    """True when no snapshot exists or fetched_at is not today."""
    try:
        from agentflow_free import inventory
        doc = inventory.load(settings.state_dir) or {}
        return str(doc.get("fetched_at") or "")[:10] != now.date().isoformat()
    except Exception:                                   # noqa: BLE001
        return True


def run(settings, now: datetime | None = None, seams=None) -> dict:
    """One §3.4 fill pass over today's free capacity. Advisory only."""
    import urllib.request

    from agentflow_free import client, scheduler

    now = now or datetime.now()
    lane = getattr(settings, "free", None) or {}
    if not lane.get("providers"):
        return {"skipped": "no [free] providers"}

    if _refresh_due(settings, now):
        try:
            from agentflow_free import inventory

            def opener(req, timeout=None):
                return urllib.request.urlopen(
                    req, timeout=min(timeout or REFRESH_TIMEOUT_S, REFRESH_TIMEOUT_S))

            inventory.refresh(lane, settings.state_dir, settings=settings,
                              opener=opener, read_secret=doctor.read_secret, now=now)
        except Exception as exc:                        # noqa: BLE001
            tick._log(settings, f"free inventory refresh failed: {exc}")

    def _ask(kind, prompt, item):
        # Free_Lane_Fewshot: when [free] fewshot is on and the item's
        # workload is over the labelled-case floor, the retrieved block
        # prepends; meta carries the count so serve() writes it on the
        # verdict row. The item's "prompt" stays the base prompt - the
        # redacted head recorded as input_head never embeds the block.
        prompt, fewshot_k = free_fewshot.attach(settings, item, prompt)
        ok, text, meta = client.ask(lane, prompt, kind=kind, settings=settings,
                                    read_secret=doctor.read_secret,
                                    repo=(item or {}).get("repo"))
        meta = dict(meta or {})
        meta["fewshot"] = fewshot_k
        return ok, text, meta

    from agentflow_loop import free_fewshot, free_ramp_emit

    seams = seams or SimpleNamespace(
        specialists=lambda: specialists.run(settings, now),
        items=lambda stage: items_for(settings, now, stage),
        ask=_ask,
        # The ramp's store: the same advisory note, plus the prediction row
        # for a workload-tagged item (Free_Lane_Ramp).
        store=lambda s, i, o, t, m: free_ramp_emit.serve(settings, now, s, i, o, t, m),
        eval_trial=None,
        eval_sweep=lambda items: _eval_sweep(settings, items),
        all_gated=None,             # scheduler's default: budget.gate per provider
        reference_grade=None)
    return scheduler.daily_fill(settings, now, seams)
