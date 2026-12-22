"""`agentflow beat`: the overseer sweep as code, emitting `needs_judgment[]`.

docs/directives/Beat_State_Machine_Directive.md - determinism research
proposal #1 (docs/notes/2026-09-25-determinism-research.md): the always-on
model overseers ran the same sweep over already-structured data every few
minutes - mail, dead runs, queue state, PR evidence. beat() is that sweep as
code: `levels.flow()` runs verbatim (watch, queue push, autosave, mailbox
hello, mail peek, then its queue work), then the three steps flow() never had:

- the death classifier's policy applied to every dead run the watch found
- the evidence check on every Review directive the workspace scan sees
- `needs_judgment[]`, the one gate between code and a model wake

A dead run the classifier cannot place, or one whose policy is `block_human`,
lands in `needs_judgment` instead of being acted on; so does a Review
directive with no usable `Evidence` record or a failing one. Everything else
is either handled deterministically or clean. Headless_Overseers' controller
beat and the Devin overseer skill consult the list - a model beat only runs
when it is non-empty; this module only produces it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from agentflow_loop import beat_known, context, death_classifier, death_facts, evidence, headless
from agentflow_loop import levels, mail_beat
from agentflow_loop import mail_fold, tick

#: The queue actor the tick's auto-retry edges are reserved for - beat is the
#: tick's own sweep, so its writes wear the same name headless._set_status uses.
ACTOR = "agentflow-tick"


@dataclass(frozen=True)
class Judgment:
    kind: str          # "dead_run_unclassified" | "dead_run_blocked" |
                       # "review_no_evidence" | "review_failed" | "new_mail"
    ref: str           # repo/directive, or a mail id
    reason: str


def beat(settings, now: datetime | None = None, *, seams=None, budget=None) -> dict:
    """One overseer sweep: flow() verbatim, then the death policy, the Review
    evidence check, and the needs_judgment list a controller checks before
    waking a model.

    Returns {"flow": <levels.flow()'s own dict, unchanged>,
             "needs_judgment": list[Judgment], "actions_taken": list[dict]}.
    """
    now = now or datetime.now()
    seams = seams or levels.default_seams()
    path = settings.state_dir / levels.STATE_FILE
    state = levels._load(path)
    flow_out = levels.flow(settings, state, now, seams, budget)
    levels._save(path, state)
    directives = _scan(settings, seams)
    needs, actions = _dead_runs(settings, flow_out, seams, directives)
    needs += _review_evidence(settings, directives)
    needs += _new_mail(settings, flow_out)
    needs, known = beat_known.apply(settings, needs, now=now)
    actions += known
    return {"flow": flow_out, "needs_judgment": needs, "actions_taken": actions}


# --- seams -----------------------------------------------------------------
#
# The scan and run-record reads the watch itself uses, taken from the same
# seams namespace so a test swaps them the way it swaps `watch`. The queue
# package imports lazily: it reads its config from the environment at import
# time and cli._export_for_queue sets it first.


def _scan(settings, seams) -> list:
    """The workspace's directives as the scanner sees them; [] on failure -
    a broken scan must not fail a beat whose flow() already ran."""
    scan = getattr(seams, "scan", None)
    try:
        if scan is None:
            from directive_queue_mcp import scanner
            scan = scanner.scan_workspace
        return list(scan(settings.workspace) or [])
    except Exception as exc:                                            # noqa: BLE001
        tick._log(settings, f"beat: workspace scan failed: {exc}")
        return []


def _last_runs(seams) -> dict:
    """runs.jsonl's latest record per (repo, file), keyed lowercase."""
    fn = getattr(seams, "last_runs", None)
    try:
        if fn is None:
            from directive_queue_mcp import runner
            fn = runner.last_runs
        return fn() or {}
    except Exception:                                                   # noqa: BLE001
        return {}


# --- dead runs: classify, act, or surface ------------------------------------


def _dead_runs(settings, flow_out: dict, seams, directives) -> tuple[list, list]:
    """Per dead run the watch found: apply the death policy, or name it for a
    human. The watch's `dead` list carries `repo/<file>` keys; the run record
    (log path, pid) comes back out of the same `last_runs` seam the watch read.
    """
    watch = flow_out.get("watch")
    dead = [str(k) for k in (watch.get("dead") or [])] if isinstance(watch, dict) else []
    if not dead:
        return [], []
    by_key = {}
    from directive_queue_mcp import scanner as _qscanner
    for d in directives:
        path = getattr(d, "path", None)
        if path is None:
            continue
        qname = _qscanner.queue_name(path)
        by_key[(str(getattr(d, "repo", "")), qname)] = d
        by_key[(str(getattr(d, "repo", "")).lower(), qname.lower())] = d
    runs = _last_runs(seams)
    needs, actions = [], []
    for key in dead:
        repo, _, file = key.partition("/")
        d = by_key.get((repo, file)) or by_key.get((repo.lower(), file.lower()))
        rec = runs.get((repo.lower(), file.lower())) or {}
        # The "exited" trigger's shape (headless.py): the same fields feed the
        # same fact-gathering, so a dead run here is classified exactly like a
        # dead run there.
        trigger = {"repo": repo, "file": file,
                   "path": str(getattr(d, "path", "") or ""),
                   "branch": str(getattr(d, "branch", "") or ""),
                   "log": rec.get("log"), "pid": rec.get("pid")}
        try:
            log_tail = headless._log_tail(trigger["log"])
            facts = headless._worktree_facts(trigger)
            from directive_queue_mcp import exitwatch
            facts.update(death_facts.from_exit(exitwatch.load_exit(trigger["log"]), log_tail))
            from directive_queue_mcp import lane_deaths
            facts.update(lane_deaths.facts(trigger["log"], repo, file))
            signature = death_classifier.classify(log_tail, facts)
        except Exception as exc:                                        # noqa: BLE001
            needs.append(Judgment("dead_run_unclassified", key,
                                  f"classifier inputs failed: {exc}"))
            continue
        if signature is None:
            needs.append(Judgment("dead_run_unclassified", key,
                                  "cause: other - no death signature matched the run's "
                                  "log tail; read the log tail and the worktree, then decide"))
            _record_unknown(settings, repo, file, log_tail, facts)
            continue
        policy = death_classifier.action_for(signature)
        note = policy.note_template.format(reason=signature.name)
        if policy.action == "block_human":
            _record_death(settings, repo, file, signature, policy, log=rec.get("log"))
            needs.append(Judgment("dead_run_blocked", key, note))
            continue
        applied = _apply(repo, file, trigger, policy, note)
        # The record lands after the apply: _requeues_used counts past requeues
        # from death_events.jsonl, so this run's own write must not be in yet.
        _record_death(settings, repo, file, signature, policy, log=rec.get("log"))
        actions.append({"ref": key, "signature": signature.name, **applied})
        if applied.get("error"):
            needs.append(Judgment("dead_run_blocked", key,
                                  f"{policy.action} could not land: {applied['error']}"))
    return needs, actions


def _apply(repo: str, file: str, trigger: dict, policy, note: str) -> dict:
    """Apply a classified dead run's policy through the queue's own service
    calls - the same ones a human/Claude makes today (nudge resumes a dead
    run's session; set_status + approve requeue it). A refused write is the
    result, never a raised error; every stop leaves the directive where the
    last good write landed."""
    from directive_queue_mcp import service
    out = {"action": policy.action, "outcome": ""}
    if policy.limit_death:
        sha = headless._salvage(trigger)            # None on a clean tree
        if sha:
            note = f"{note}; salvaged WIP {sha}"
    if policy.action == "salvage_wip":
        sha = headless._salvage(trigger)
        if sha:
            note = f"{note}; salvaged WIP {sha}"
        res = service.nudge(repo, file, note, actor=ACTOR)
        if "error" not in res:
            out["outcome"] = ("resumed via nudge"
                              + (f" on salvaged WIP {sha}" if sha else ""))
            return out
        out["nudge_refused"] = res["error"]     # falls through to the requeue path
    if policy.action in ("salvage_wip", "requeue", "reroute_install"):
        if policy.action == "requeue":
            try:
                used = (headless._requeues_used(repo, file, True) if policy.limit_death
                        else headless._requeues_used(repo, file))
            except Exception:                                           # noqa: BLE001
                used = 0
            if used >= policy.max_requeues:
                res = service.set_status(repo, file, "Blocked", "In progress", actor=ACTOR,
                                         note=f"{note}; requeue cap {policy.max_requeues} spent")
                out["outcome"] = "blocked (requeue cap spent)"
                if "error" in res:
                    out["error"] = res["error"]
                return out
        assigned_to = None
        if policy.action == "reroute_install":
            try:
                assigned_to = headless._sibling_assignee(trigger)
            except Exception:                                           # noqa: BLE001
                assigned_to = None
            if assigned_to is None:
                res = service.set_status(repo, file, "Blocked", "In progress",
                                         note=note, actor=ACTOR)
                out["outcome"] = "blocked (no sibling install to reroute to)"
                if "error" in res:
                    out["error"] = res["error"]
                return out
        return _requeue(service, repo, file, note, assigned_to, out)
    out["error"] = f"no handler for action {policy.action!r}"
    return out


def _requeue(service, repo: str, file: str, note: str, assigned_to, out: dict) -> dict:
    """Blocked -> Queued -> Approved: the auto-retry marker opens the tick's
    one Blocked -> Queued edge (queue_block._auto_retry), and service.approve -
    the human's own call - lands the last edge and the dispatch decision."""
    from directive_queue_mcp import queue_block
    res = service.set_status(repo, file, "Blocked", "In progress", note=note, actor=ACTOR)
    if "error" in res:
        out["outcome"], out["error"] = "block refused", res["error"]
        return out
    marker = f"{queue_block.AUTO_RETRY_MARKER} {note}"
    res = service.set_status(repo, file, "Queued", "Blocked", note=marker,
                             assigned_to=assigned_to, actor=ACTOR)
    if "error" in res:
        out["outcome"], out["error"] = "blocked (requeue refused)", res["error"]
        return out
    res = service.approve(repo, file, assigned_to=assigned_to, note=marker, actor=ACTOR)
    if "error" in res:
        out["outcome"], out["error"] = "queued (approve refused)", res["error"]
        return out
    out["outcome"] = "requeued" + (f" to {assigned_to}" if assigned_to else "")
    return out


def _death_dir():
    """Death records live beside runs.jsonl - headless._death_dir's answer."""
    return headless._death_dir()


def _record_death(settings, repo: str, file: str, signature, policy, log=None) -> None:
    """One line of death_events.jsonl per classified death - bookkeeping, not
    an action: it never moves the directive. `log` lets the dead run's
    .exit.json evidence (when an exit watcher wrote it) ride the record."""
    try:
        death_classifier.record_death(_death_dir() / "death_events.jsonl",
                                      repo=repo, directive=file,
                                      signature=signature, policy=policy,
                                      extra=headless._exit_extra(log))
    except Exception as exc:                                            # noqa: BLE001
        tick._log(settings, f"beat: death record failed: {exc}")


def _record_unknown(settings, repo: str, file: str, log_tail: str, facts: dict) -> None:
    """An unclassified death's inputs, recorded for a human/Claude weighing a
    new seed signature - advisory only, never promoted automatically."""
    try:
        from agentflow_loop import free_ramp
        death_classifier.record_unknown(_death_dir() / "unknown_signatures.jsonl",
                                        repo=repo, directive=file,
                                        diagnosis="unclassified at beat; needs judgment",
                                        log_tail=log_tail, facts=facts,
                                        free_hint=free_ramp.unknown_hint(repo, file,
                                                                         settings=settings))
    except Exception as exc:                                            # noqa: BLE001
        tick._log(settings, f"beat: unknown-signature record failed: {exc}")


# --- Review directives: the evidence check ------------------------------------


def _review_evidence(settings, directives) -> list:
    """Per directive the scan sees in Review: the Evidence record for its
    recorded Head commit. A clean suite/scope with a clean merge passes through
    (the merge queue's input, another directive's scope); a missing record or a
    failing suite needs a model's judgment."""
    out = []
    for d in directives:
        if getattr(d, "queue_label", None) != "Review":
            continue
        repo = str(getattr(d, "repo", "") or "")
        path = getattr(d, "path", None)
        if not repo or path is None:
            continue
        ref = f"{repo}/{getattr(d, 'queue_name', '') or path.name}"
        head = None
        try:
            from directive_queue_mcp import store
            head = getattr(store.read_state(path), "head_commit", None)
        except Exception:                                               # noqa: BLE001
            head = None
        if not head:
            out.append(Judgment("review_no_evidence", ref,
                                "in Review with no recorded Head commit"))
            continue
        try:
            ev = evidence.read(repo, head, settings.state_dir)
        except Exception:                                               # noqa: BLE001
            ev = None
        if ev is None:
            out.append(Judgment("review_no_evidence", ref,
                                f"no evidence record for head {str(head)[:12]} - never verified"))
            continue
        failed = ev.suite.get("failed") if isinstance(ev.suite, dict) else None
        if failed is None:
            out.append(Judgment("review_failed", ref,
                                "the evidence record carries no suite verdict"))
        elif failed > 0:
            out.append(Judgment("review_failed", ref,
                                f"evidence suite: {failed} test(s) failed"))
        elif not ev.merged_tree:
            out.append(Judgment("review_failed", ref,
                                "merge_divergence: the verified head does not merge cleanly"))
    return out


# --- mail ---------------------------------------------------------------------


def _new_mail(settings, flow_out: dict) -> list:
    """flow()'s mail peek as judgments: one per unread message where the kept
    peeked records name it, one per recipient otherwise."""
    mail = flow_out.get("mail")
    if not isinstance(mail, dict):
        return []
    fresh = {str(name): n for name, n in mail.items()
             if isinstance(n, int) and n > 0}
    if not fresh:
        return []
    try:
        recs = mail_beat.unread(Path(settings.state_dir))
    except Exception:                                                   # noqa: BLE001
        recs = []
    try:
        recs, fresh = mail_fold.apply(settings, recs, fresh)
    except Exception as exc:                                            # noqa: BLE001
        tick._log(settings, f"mail fold failed, using unfolded mail: {str(exc)[:200]}")
    out, seen = [], set()
    for rec in recs:
        name = str(rec.get("to_name") or "")
        if name in fresh:
            out.append(Judgment("new_mail", str(rec.get("id") or name),
                                f"unread mail for {name} from {rec.get('from') or '?'}"))
            seen.add(name)
    for name in sorted(set(fresh) - seen):
        out.append(Judgment("new_mail", name,
                            f"{fresh[name]} unread message(s) for {name}"))
    return out


# --- the model beat's brief: capped assembly, never a launch --------------------
#
# Context_Beat_Directive: when needs_judgment[] is non-empty a controller may
# wake a cheap model; beat_brief builds - and only builds - the prompt it would
# get. Items ride in through context.assemble under [context] beat_max (the
# ledger's smart_size ceiling for (model, "beat") when it has the samples);
# raw files are never concatenated. The beat still never approves, merges,
# marks Done, edits live config or messages Robert.

#: The ledger session the assembled briefs record under: `agentflow budget
#: context` lists them there, and smart_ceilings learns (model, "beat") from them.
LEDGER_SESSION = "beat"

#: The standing rule every model beat is bound by, riding the brief as a
#: `decision` item (a hot tag, weighted first so it always leads).
_CHARTER = ("You are the context beat. For each item below, name the judgment "
            "call within delegate authority, or escalate it back through "
            "needs_judgment[]; you never approve, merge, mark Done, edit live "
            "config, or message Robert.")

#: Judgment kind -> the item tag it rides under in the beat's needs table
#: (mail + queue + decision). A kind the map does not know falls to "note",
#: which the beat's needs exclude: an unmapped judgment is dropped from the
#: brief rather than smuggled in under a wrong tag.
_KIND_TAG = {"new_mail": "mail",
             "dead_run_unclassified": "queue", "dead_run_blocked": "queue",
             "review_no_evidence": "queue", "review_failed": "queue"}


def beat_brief(settings, judgments, *, model: str = "",
               now: datetime | None = None) -> str:
    """The capped prompt a model beat would get for a non-empty needs_judgment[].

    Assembled through context.assemble under [context] beat_max; with
    smart_size on, the ledger's measured ceiling for (model, "beat") replaces
    it once it has the samples. `model` is the model the beat would launch
    with ([dispatch] cheap_model by default) so the ledger lookup and the
    recorded turn key on the same pair. The assembled brief is recorded in the
    context ledger under LEDGER_SESSION. Empty judgments -> "" and no record.
    """
    js = list(judgments or [])
    if not js:
        return ""
    now = now or datetime.now()
    policy = context._policy(settings)
    model = model or str((getattr(settings, "dispatch", None) or {})
                         .get("cheap_model") or "")
    items = [context.Item(tag="decision", text=_CHARTER, weight=100)]
    for j in js:
        kind = str(getattr(j, "kind", "") or "")
        ref = str(getattr(j, "ref", "") or "")
        reason = str(getattr(j, "reason", "") or "")
        items.append(context.Item(tag=_KIND_TAG.get(kind, "note"),
                                  text=f"{kind}: {ref} - {reason}"))
    smart = _ceilings(settings) if getattr(policy, "smart_size", False) else None
    brief = context.assemble(items, "beat",
                             budget_tokens=int(policy.beat_max or 0),
                             model=model, smart=smart)
    _record_brief(settings, brief, model, now)
    return brief


def _ceilings(settings) -> dict:
    """smart_ceilings' measured ceilings for smart_size; {} on any gap so the
    configured beat_max stands."""
    try:
        from agentflow_budget import context as budget_context
        from agentflow_budget import store
        from agentflow_loop import spend
        state = store.load(Path(settings.state_dir) / "budget.json")
        return budget_context.smart_ceilings(
            state, registry=spend._agent_registry(settings))
    except Exception:                                                   # noqa: BLE001
        return {}


def _record_brief(settings, brief: str, model: str, now: datetime) -> None:
    """The assembled brief as one turn in the context ledger under the beat's
    session: `agentflow budget context` lists it there, and smart_ceilings has
    (model, "beat") once enough beats have recorded. A one-time spawn record in
    agents.jsonl makes the ledger row wear step "beat". Best-effort - a ledger
    that cannot be written never eats the brief."""
    try:
        from agentflow_budget import store
        from directive_queue_mcp import ids
        state_dir = Path(settings.state_dir)
        path = state_dir / "budget.json"
        state = store.load(path)
        rec = state.setdefault("context", {}).setdefault(
            LEDGER_SESSION, {"project": "beat", "parent": "", "work": "",
                             "parent_confidence": "", "turns": []})
        rec.setdefault("turns", []).append(
            {"ts": now.isoformat(), "model": model,
             "context": context.estimate_tokens(brief), "output": 0,
             "kind": "beat"})
        store.save(path, state)
        if LEDGER_SESSION not in ids.registry(state_dir):
            ids.record_spawn(
                state_dir,
                ids.Agent(LEDGER_SESSION, actor="agentflow-beat"),
                kind="beat", model=model,
                install=str(getattr(settings, "name", "") or ""))
    except Exception as exc:                                            # noqa: BLE001
        tick._log(settings, f"beat: ledger record failed: {exc}")
