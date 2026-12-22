"""The cloud-devin launch core both roads to a paid session share (D1c):
`spawn --where cloud-devin` (spawn_live.run) and the dispatcher honoring a
row's `Execute-On` (service._dispatch), so the two cannot drift.

admit() is the fail-closed admission: the lane verdict plus the master
dry_run check. prepare() resolves everything that must exist before any
write - the canonical repo URL, the secret-scanned prompt, the API key.
launch() is the sequence from an Approved row: the In progress claim, the
session POST (Blocked on failure), the ledger row BEFORE any poll, the
session URL into the row's log, the handle record. route() is the
dispatcher's decision for one Approved row; dispatch() runs launch() for it
once _dispatch's own claim checks have passed.
"""

from __future__ import annotations

import os
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from agentflow_loop.cloud_agents import (
    base_branch, dead, devin_adapter, holds, http, lane, ledger, pilot, prompt, repo_url,
    select)
from agentflow_loop.cloud_agents import settings as cloud_settings
from agentflow_loop.cloud_agents.adapter import AdapterError

#: The status-log note a held cloud row carries; its first line after the
#: row's latest status move is when the hold began (fallback_after_min).
HOLD_MARK = "cloud-devin held: "
D3_REFUSAL = "cloud-claude is not built yet (D3)"


def new_run_id(prefix: str) -> str:
    return f"{prefix}-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"


def note_refusal(settings, reason: str, provider: str = "devin") -> None:
    """One `refused` row on the cloud hold ledger (holds.py) for a launch the
    lane answered with a refusal instead of a session. Never raises."""
    holds.record(settings, provider, "refused", reason)


def admit(settings, cfg=None) -> tuple:
    """(cfg, reasons): every lane reason plus the master safety - a config
    that still says dry_run may never send, whatever the gates say."""
    cfg = cfg if cfg is not None else cloud_settings.load(settings)
    verdict = lane.evaluate("devin", cfg, lane.default_seams(settings))
    reasons = list(verdict.reasons)
    if cfg.dry_run:
        reasons.append("[cloud_agents] dry_run is true")
    return cfg, reasons


def _composed_persona(agent_type: str | None = None, persona: str | None = None,
                      *, default_type: str | None = None) -> tuple[str | None, str | None]:
    """(preamble, None) or (None, hold) for a cloud-devin session.

    Cloud prompts were the one launch path that discarded the queue's type /
    persona composition. Build rows keep dispatch's no-row behavior exactly
    (the default builder persona only); review rows default to the reviewer
    job even when the row carries no explicit type, because a pilot cloud
    review is that job by construction.
    """
    try:
        from agentflow_loop.config import REPO_ROOT
        from directive_queue_mcp import agent_types
        typed = agent_types.compose("devin", agent_type or default_type, persona,
                                    Path(REPO_ROOT))
    except Exception as exc:                                            # noqa: BLE001
        return None, f"cloud type/persona composition unavailable ({exc})"
    if typed.hold:
        return None, typed.hold
    return typed.preamble, None


def open_session_for_file(settings, repo: str, filename: str):
    """The file's open cloud-devin ledger row, or None. The ledger read keeps
    the lane's existing fail-soft posture; the route's admission verdict is
    still the fail-closed spend gate."""
    try:
        rows = lane._read_runs(settings)
    except Exception:                                            # noqa: BLE001
        rows = []
    return ledger.open_session(rows, repo, filename, provider="devin")


@dataclass(frozen=True)
class Prepared:
    repo: str
    slug: str
    branch: str
    run_id: str
    prompt_text: str
    key: str = field(repr=False)
    org_id: str = field(repr=False, default="")
    mode: str = "build"            # "build" | "review" (the Tower pilot)
    pr: int | None = None          # the reviewed PR's number in review mode


def prepare(*, repo: str, slug: str, directive_text: str, settings,
            branch: str, base_branch: str, run_id: str,
            agent_type: str | None = None, persona: str | None = None) -> tuple:
    """(Prepared, None) or (None, reason). Writes nothing: the URL comes from
    the checkout's canonical remote (missing = refuse, never guess); the key
    and org id are read here at call time and go only to the adapter - never
    the handle, the row, the log or the prompt."""
    url = repo_url.canonical_repo_url(repo)
    if url is None:
        return None, f"no canonical remote for {repo}"
    persona_text, why = _composed_persona(agent_type, persona)
    if why:
        return None, why
    try:
        prompt_text = prompt.build_prompt(
            directive_text=directive_text, persona_text=persona_text or "", repo_url=url,
            base_branch=base_branch, branch=branch, run_id=run_id,
            setup=cloud_settings.load(settings).setup_for(repo))
    except ValueError as exc:
        return None, str(exc)
    key = devin_adapter.load_key(settings)
    if key is None:
        return None, "no Devin API key (DEVIN_API_KEY) in the key/secrets file"
    org_id = devin_adapter.load_org_id(settings)
    if org_id is None:
        return None, "no Devin org id (DEVIN_ORG_ID) in the key/secrets file"
    return Prepared(repo, slug, branch, run_id, prompt_text, key, org_id), None


def _url_slug(url: str) -> str:
    """"acct/name" out of the canonical https://github.com/acct/name URL."""
    return url.split("github.com/", 1)[-1].removesuffix(".git").strip("/")


def _gh_pr_facts(repo_root: Path, slug: str, number: int) -> dict:
    """{branch, paths} for PR `number`: one read-only `gh pr view` call (the
    head branch the gate's builder check needs, and the changed-file list the
    classifier reads). Raises RuntimeError on any failure so the caller
    refuses closed instead of guessing."""
    import json
    import subprocess
    no_window = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        out = subprocess.run(
            ["gh", "pr", "view", str(number), "--repo", slug,
             "--json", "headRefName,files"],
            cwd=repo_root, capture_output=True, text=True, encoding="utf-8",
            errors="replace", stdin=subprocess.DEVNULL,
            creationflags=no_window, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"gh pr view failed: {exc}") from exc
    if out.returncode != 0:
        detail = (out.stderr or out.stdout or "gh pr view failed").strip()
        raise RuntimeError(detail[:200])
    data = json.loads(out.stdout or "{}")
    return {"branch": str(data.get("headRefName") or ""),
            "paths": [str(f.get("path")) for f in (data.get("files") or [])
                      if isinstance(f, dict) and f.get("path")]}


def prepare_review(*, repo: str, slug: str, directive_text: str, settings, cfg,
                   repo_root: Path, base_branch: str, run_id: str,
                   pr_reader=None, rows=(), protected=(),
                   need_key: bool = True,
                   agent_type: str | None = None, persona: str | None = None) -> tuple:
    """(Prepared, None) or (None, reason) for a pilot review launch. The row
    must name `Review-PR: <n>`; the PR's changed paths (one `gh pr view`)
    classify it, the pilot gate refuses what it must, and only then do the
    prompt and the key reads run - nothing paid starts on a refusal.
    `need_key=False` is the dry-run preview, which reads no secret."""
    number = pilot.review_target(directive_text)
    if number is None:
        return None, "the row names no 'Review-PR: <n>' - a pilot cloud row "\
                     "reviews a named pull request"
    url = repo_url.canonical_repo_url(repo)
    if url is None:
        return None, f"no canonical remote for {repo}"
    reader = pr_reader or _gh_pr_facts
    try:
        facts = reader(repo_root, _url_slug(url), number)
    except Exception as exc:                                    # noqa: BLE001
        return None, f"PR #{number} facts unreadable ({exc})"
    branch = str(facts.get("branch") or "")
    if not branch:
        return None, f"PR #{number} names no head branch"
    classes = {pilot.classify_pr(facts.get("paths") or ())}
    builder = pilot.builder_where(repo, branch, rows)
    refusal = pilot.pilot_gate(repo, classes, cfg, protected,
                               builder_where=builder)
    if refusal:
        return None, refusal
    persona_text, why = _composed_persona(agent_type, persona, default_type="reviewer")
    if why:
        return None, why
    try:
        prompt_text = prompt.build_prompt(
            directive_text=directive_text, persona_text=persona_text or "", repo_url=url,
            base_branch=base_branch, branch=branch, run_id=run_id,
            mode="review", pr=number)
    except ValueError as exc:
        return None, str(exc)
    key = org_id = None
    if need_key:
        key = devin_adapter.load_key(settings)
        if key is None:
            return None, "no Devin API key (DEVIN_API_KEY) in the key/secrets file"
        org_id = devin_adapter.load_org_id(settings)
        if org_id is None:
            return None, "no Devin org id (DEVIN_ORG_ID) in the key/secrets file"
    return Prepared(repo, slug, branch, run_id, prompt_text,
                    key or "", org_id or "", mode="review", pr=number), None


def launch(prep: Prepared, *, settings, cfg, path: Path, file: str,
           repo_root: Path, claim, client=None, warn=None) -> tuple:
    """(record, None) or (None, reason). `claim(branch)` makes the
    Approved -> In progress write and returns a refusal reason or None; a
    refusal leaves the row as it is and sends nothing."""
    from directive_queue_mcp import config as queue_config
    from directive_queue_mcp import service as queue_service
    from directive_queue_mcp import store

    open_row = open_session_for_file(settings, repo_root.name, file)
    if open_row is not None:
        return None, (f"already live: {open_row.get('provider_session_id')}")
    refused = claim(prep.branch)
    if refused:
        return None, refused
    request = devin_adapter.DevinRequest(
        body=devin_adapter.build_request(
            prep.prompt_text, run_id=prep.run_id, slug=prep.slug, repo=prep.repo,
            install=getattr(settings, "name", "") or "",
            max_acu_limit=cfg.acu_limit(),
            schema=devin_adapter.result_schema()),
        run_id=prep.run_id, slug=prep.slug, repo=prep.repo, branch=prep.branch,
        mode=prep.mode, pr=prep.pr)
    adapter = devin_adapter.DevinAdapter(client or http.UrllibClient(), prep.key,
                                         prep.org_id)
    try:
        handle = adapter.create(request)
    except AdapterError as exc:
        # exc text is already key-scrubbed by the client and the adapter.
        why = str(exc) + (" [cloud quota]" if dead.quota_error(exc) else "")
        note_refusal(settings, f"cloud launch failed: {why}")
        queue_service.set_status(
            prep.repo, file, "Blocked", "In progress", branch=prep.branch,
            note=f"cloud-devin launch failed: {why}", actor="cloud-devin")
        return None, f"cloud launch failed: {why}"

    # The ledger row lands BEFORE any poll (spec 1.4 step 5): a crash after
    # this point cannot orphan a paid session.
    log_path = Path(queue_config.DISPATCH_LOG_DIR) / (
        f"{repo_root.name}_{Path(file).stem}_cloud-devin_{prep.run_id}.log")
    try:
        ledger.write_cloud_row(repo_root.name, file, handle, log_path, live=True)
    except Exception as exc:                                    # noqa: BLE001
        # create() already won: a paid session exists with no runs.jsonl row.
        # Block the queue row and name the session id/URL in the note so the
        # orphan is findable instead of the row sitting In progress forever.
        why = f"ledger write failed: {exc}"
        queue_service.set_status(
            prep.repo, file, "Blocked", "In progress", branch=prep.branch,
            note=(f"cloud-devin {why} - orphan session "
                  f"{handle.session_id} {handle.url}")[:300],
            actor="cloud-devin")
        return None, f"cloud {why} (orphan session {handle.session_id})"
    try:
        store.append_log(path, repo_root,
                         f"cloud-devin session: {handle.url}", "cloud-devin")
    except store.StoreError as exc:
        # The ledger row already holds the session id and URL; the log line
        # is audit and must not hide the handle from the operator.
        if warn is not None:
            warn(f"session log append failed: {exc}")
    holds.clear(settings, "devin")          # a session started: the streak ends
    return {
        "where": handle.where, "session_id": handle.session_id,
        "url": handle.url, "run_id": prep.run_id, "slug": prep.slug,
        "repo": repo_root.name, "branch": prep.branch,
        "created_at": handle.created_at, "file": file,
        "mode": prep.mode, "pr": prep.pr}, None


# --- the dispatcher's Execute-On route ---------------------------------------


@dataclass
class Route:
    """route()'s answer. `result` set = _dispatch returns it as is; `prepared`
    set = launch via dispatch() after the claim checks; neither = dispatch
    locally, with `local_hold` the admission verdict when `consulted`."""
    result: dict | None = None
    prepared: Prepared | None = None
    consulted: bool = False
    local_hold: str | None = None
    note: str = ""
    reason: str = ""
    hold_mark: str = ""
    refusal: str = ""          # a held row's hold-ledger reason, written after the vote
    settings: object = None
    cfg: object = None


def _load_settings():
    from agentflow_loop import config
    return config.load()


def _entry_parts(entry: str):
    parts = entry.split(" · ", 2)
    if len(parts) != 3:
        return None, ""
    try:
        return datetime.strptime(parts[0], "%Y-%m-%d %H:%M"), parts[2]
    except ValueError:
        return None, parts[2]


def held_since(log) -> datetime | None:
    """When the current cloud hold began: the earliest HOLD_MARK line after
    the row's latest status move, else None."""
    since = None
    for entry in reversed(tuple(log or ())):
        stamp, text = _entry_parts(entry)
        if text.startswith(HOLD_MARK):
            since = stamp or since
        elif " → " in text.split(" — ", 1)[0]:
            break
    return since


def _directive_text(info) -> str:
    from directive_queue_mcp import queue_block as qb
    text = info.path.read_text(encoding="utf-8", errors="replace")
    match = qb._BLOCK_RE.search(text)
    return (text[:match.start()] + text[match.end():]).strip() + "\n" if match else text


def route(info, state, *, role: str, local_hold, now=None) -> Route:
    """The lane for one Approved row. An explicit Execute-On wins (choose_where,
    spec 3.3) and never consults `local_hold` - cloud rows hold no local slot;
    without one, choose_where's role rules see the local verdict as
    `local_saturated`. Never raises for a row without the field: anything odd
    there is today's local dispatch."""
    explicit = state.execute_on if state.execute_on not in (None, "local") else None
    try:
        settings = _load_settings()
        cfg = cloud_settings.load(settings)
    except Exception as exc:                                    # noqa: BLE001
        if explicit is None:
            return Route()
        why = f"Execute-On {explicit}: install settings unreadable ({exc})"
        return Route(result={"error": f"held: {why}", "status": state.status,
                             "held": [why]})
    if explicit is None and not cfg.enabled:
        return Route()                       # the default install: unchanged
    if not cfg.enabled:
        # The kill switch means "no cloud", not "run it locally anyway": an
        # explicit Execute-On holds Approved instead of silently spending a
        # local slot on work the operator routed off this install.
        why = f"Execute-On {explicit}: [cloud_agents] enabled is false"
        note_refusal(settings, why)
        return Route(result={"error": f"held: {why}", "status": state.status,
                             "held": [why]})
    from directive_queue_mcp import config as queue_config
    out = Route(settings=settings, cfg=cfg)
    if explicit is None:
        out.local_hold, out.consulted = local_hold(), True
    reasons: list = []
    # a lane-limit hold waits for its reset: it is not saturation to route around
    from directive_queue_mcp import lane_gate
    signals = {"explicit": explicit, "local_saturated": bool(out.local_hold)
               and not lane_gate.is_lane_hold(out.local_hold)}
    if cfg.enabled:
        try:
            cfg, reasons = admit(settings, cfg)
        except Exception as exc:                                # noqa: BLE001
            reasons = [f"cloud lane unreadable ({exc})"]
        signals["devin_quota_ok"] = not reasons
    choice = select.choose_where(role, info.repo, signals, cfg,
                                 queue_config.PROTECTED_REPOS)
    if getattr(choice, "gated", False):
        why = f"Execute-On {explicit}: {role} not in [cloud_agents].roles"
        return Route(result={"error": f"held: {why}", "status": state.status,
                             "held": [why]})
    out.reason = choice.reason
    if choice.where == "cloud-claude":
        if explicit:
            out.result = {"error": D3_REFUSAL, "status": state.status}
            note_refusal(settings, D3_REFUSAL, provider="claude")
        return out                    # a role default to an unbuilt lane: local
    if choice.where != "cloud-devin":
        if explicit:
            out.note = f"; where=local ({choice.reason})"
        return out
    open_row = open_session_for_file(settings, info.repo, info.queue_name)
    if open_row is not None:
        # A second cloud session for the same file is duplicate paid work,
        # not capacity the fallback clock may route around. This hold wins
        # over every admission reason - including the lane cap the open
        # session itself contributes to - so the operator sees the real cause.
        why = f"already live: {open_row.get('provider_session_id')}"
        out.result = {"error": f"held: {why}", "status": state.status,
                      "held": [why]}
        mark = f"{HOLD_MARK}{why}"[:300]
        if not any(mark in str(entry) for entry in (state.log or ())):
            out.hold_mark = mark
        return out
    if reasons:
        since = held_since(state.log)
        now = now or datetime.now()
        if since is not None and lane.fallback_due(since, now, cfg):
            out.note = (f"; where=local (cloud-devin held since {since:%Y-%m-%d %H:%M}, "
                        f"fallback_after_min={cfg.fallback_after_min})")
            return out
        why = "; ".join(reasons)
        if explicit is None:
            # A role-derived row falls back to local; the note records the
            # cloud attempt like every other where=local answer does.
            out.note = f"; where=local (cloud-devin admission: {why})"
            return out
        if since is None:
            # _dispatch writes the mark only after the remote vote clears the
            # row - a peer's claim must not collect a spurious local mark.
            out.hold_mark = f"{HOLD_MARK}{why}"[:300]
        out.refusal = f"cloud-devin admission: {why}"
        out.result = {"error": f"held: cloud-devin admission: {why}",
                      "status": state.status, "held": [f"cloud-devin admission: {why}"]}
        return out
    from directive_queue_mcp import worktree
    repo_root = queue_config.WORKSPACE_ROOT / info.repo
    if getattr(cfg.pilot, "configured", False):
        # The Tower pilot: EVERY cloud-devin launch on this install is a
        # read-only review of the PR the row names - a builder row refuses.
        prep, err = prepare_review(
            repo=info.repo, slug=Path(info.queue_name).stem,
            directive_text=_directive_text(info), settings=settings, cfg=cfg,
            repo_root=repo_root,
            base_branch=state.base_branch or base_branch.default_branch(repo_root),
            run_id=new_run_id("dispatch"),
            rows=lane._read_runs(settings),
            protected=queue_config.PROTECTED_REPOS,
            agent_type=getattr(state, "agent_type", None),
            persona=getattr(state, "persona", None))
    else:
        prep, err = prepare(
            repo=info.repo, slug=Path(info.queue_name).stem,
            directive_text=_directive_text(info), settings=settings,
            branch=state.branch or worktree.branch_name(info.repo, info.queue_name),
            base_branch=state.base_branch or base_branch.default_branch(repo_root),
            run_id=new_run_id("dispatch"),
            agent_type=getattr(state, "agent_type", None),
            persona=getattr(state, "persona", None))
    if prep is None:
        if explicit is None:
            out.note = f"; where=local (cloud-devin not launchable: {err})"
            return out
        out.result = {"error": f"cloud-devin: {err}", "status": state.status}
        note_refusal(settings, f"cloud-devin: {err}")
        return out
    out.prepared = prep
    return out


def dispatch(cloud: Route, info, *, claim, client=None) -> dict:
    """launch() for a routed row; `claim(branch, note)` is _dispatch's own
    compare-and-swap claim. The row reads In progress only after a claim win."""
    from directive_queue_mcp import config as queue_config
    from directive_queue_mcp import store
    prep = cloud.prepared
    note = (f"dispatched cloud-devin on {queue_config.INSTALL_NAME or 'unconfigured'} "
            f"(run {prep.run_id}); where=cloud-devin ({cloud.reason})")
    record, err = launch(
        prep, settings=cloud.settings, cfg=cloud.cfg, path=info.path,
        file=info.queue_name, repo_root=queue_config.WORKSPACE_ROOT / info.repo,
        claim=lambda branch: claim(branch, note), client=client,
        warn=lambda line: print(f"queue: {line}", file=sys.stderr))
    if err:
        return {"error": err, "status": store.read_state(info.path).status}
    return {"status": "In progress", **record}
