"""The opencode dispatch lane: which queue rows it may take, the model it runs,
the bounded drain that launches them, and the beat line counting its runs.

A row reaches the lane only by opt-in - a `| Policy |` stamp named in
`[opencode] lane_policies` (default: untested-module) - and only when every
gate in `row_reason` holds. The drain hands an eligible row to the queue's own
dispatch (service.approve / service.redispatch with lane_kind="opencode"), so the
claim, worktree, prompt, status-log line and run record are the dispatcher's,
and the launched process is `agentflow opencode run <worktree> --prompt-file
<file> --directive <file>`. opencode_agent's own gates (allow-list, registry,
smoke, usage, denies, timeout) run again inside that process - this module adds
routing, never permission.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

LANE = "opencode"
DEFAULT_MAX_CONCURRENT = 4
DEFAULT_POLICIES = ("untested-module",)
ELIGIBLE_STATUSES = ("Queued", "Approved")
# A registry older than this is stale: the toml list answers instead.
REGISTRY_FRESH_S = 7 * 24 * 3600
# The dispatcher's own unattended identity for an Approved row; a Queued row is
# approved under the Policy stamp's actor (queue_block._policy_approval).
DRAIN_ACTOR = "agentflow-tick"

_STAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")
_PATH_RULE_RE = re.compile(r"^(?:Read|Write|Edit)\((?P<path>.*)\)$", re.DOTALL)
_EXEC_RULE_RE = re.compile(r"^Exec\((?P<prefix>.*)\)$", re.DOTALL)
# Exec needs the lane can never honour: opencode_agent's denies refuse them, so a
# row declaring one would only die mid-run - it stays on its assignee's lane.
_EXEC_OUT_OF_LANE = ("git push", "git merge", "git remote", "git config", "gh",
                     "curl", "wget", "invoke-webrequest", "invoke-restmethod", "iwr")


def lane_config(settings) -> dict:
    """opencode_agent.normalise_config plus the two routing keys this lane reads:
    `max_concurrent` (a positive int, default 4) and `lane_policies` (the Policy
    stamps that opt a row in, default ["untested-module"])."""
    from agentflow_loop import opencode_agent
    raw = getattr(settings, "opencode", None)
    raw = raw if isinstance(raw, dict) else {}
    cfg = opencode_agent.normalise_config(raw)
    cap = raw.get("max_concurrent")
    cfg["max_concurrent"] = cap if (isinstance(cap, int) and not isinstance(cap, bool)
                                    and cap > 0) else DEFAULT_MAX_CONCURRENT
    policies = raw.get("lane_policies")
    if isinstance(policies, (list, tuple)) and all(isinstance(p, str) for p in policies):
        cfg["lane_policies"] = [p.strip().lower() for p in policies if p.strip()]
    else:
        cfg["lane_policies"] = list(DEFAULT_POLICIES)
    return cfg


def _inside_worktree(path: str) -> bool:
    text = path.strip().strip('"').strip("'").replace("\\", "/")
    if not text or text.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", text):
        return False
    return ".." not in text.split("/")


def needs_problems(rules) -> list[str]:
    """Each `## Sandbox needs` rule the lane cannot take, named. Repo-scoped only:
    Exec() (minus the push/merge/remote/network family) and a Read/Write/Edit of a
    relative path inside the worktree; anything else - an outside path, Copy(),
    Download(), an mcp__ grant, an unknown kind - keeps the row off this lane."""
    problems = []
    for rule in rules or ():
        rule = str(rule).strip()
        exec_match = _EXEC_RULE_RE.match(rule)
        if exec_match:
            prefix = " ".join(exec_match.group("prefix").split()).lower()
            if any(prefix == bad or prefix.startswith(bad + " ") for bad in _EXEC_OUT_OF_LANE):
                problems.append(f"{rule} needs push/remote/network rights")
            continue
        path_match = _PATH_RULE_RE.match(rule)
        if path_match and _inside_worktree(path_match.group("path")):
            continue
        problems.append(f"{rule} reaches outside the worktree")
    return problems


def _is_human(assigned_to: str | None) -> bool:
    from directive_queue_mcp import queue_block as qb
    who = (assigned_to or "").strip().lower()
    return who == "robert" or who.startswith("robert-") or who in qb.HUMAN_ACTORS


@dataclass(frozen=True)
class Row:
    """One queue row as the lane judges it, read fresh at pick time."""
    repo: str
    file: str
    path: Path
    status: str | None
    assigned_to: str | None
    policy: str | None
    execute_on: str | None = None
    branch: str | None = None
    queued_at: str = ""
    text: str = ""
    state: object = None


def policy_kind(policy: str | None) -> str:
    return (policy or "").strip().split(":", 1)[0].lower()


def row_reason(row: Row, cfg: dict, protected, *, unmet=None) -> str | None:
    """None when the lane may take `row`, else the first failing gate, named.
    Fail closed: every gate must hold. `unmet(row)` lists unresolved Depends on
    entries; it runs last because it is the one gate that reads git."""
    if cfg.get("enabled") is not True:
        return "opencode lane disabled ([opencode] enabled is not true)"
    kind = policy_kind(row.policy)
    if not kind or kind not in cfg.get("lane_policies", ()):
        return f"Policy {row.policy or 'none'} is not opted into the opencode lane"
    if row.repo in (protected or ()):
        return f"protected repo {row.repo}"
    if row.repo not in cfg.get("allowed_repos", ()):
        return f"repo {row.repo} is not in [opencode].allowed_repos"
    if row.status not in ELIGIBLE_STATUSES:
        return f"status {row.status or 'none'} is not Queued/Approved"
    if _is_human(row.assigned_to):
        return f"assigned to a human ({row.assigned_to})"
    if (row.execute_on or "local").strip().lower() != "local":
        return f"Execute-On {row.execute_on}: not a local row"
    from directive_queue_mcp import sandbox
    needs = sandbox.parse_needs(row.text or "")
    if needs.malformed:
        return f"malformed sandbox needs: {'; '.join(needs.malformed)}"
    problems = needs_problems(needs.rules)
    if problems:
        return f"sandbox needs outside the lane: {'; '.join(problems)}"
    held = list(unmet(row)) if unmet else []
    if held:
        return f"unmet dependencies: {'; '.join(held)}"
    return None


def load_registry(state_dir, *, now=None) -> tuple[set, set, bool]:
    """(refused ids, allowed ids, fresh) from `<state_dir>/opencode/models.json`
    (opencode_agent_guard.load_registry's reading). Fresh = readable and written
    within REGISTRY_FRESH_S."""
    from agentflow_loop import opencode_agent_guard
    refused, allowed, readable = opencode_agent_guard.load_registry(state_dir)
    fresh = False
    if readable:
        try:
            mtime = (Path(state_dir) / "opencode" / "models.json").stat().st_mtime
            fresh = ((now if now is not None else time.time()) - mtime) < REGISTRY_FRESH_S
        except OSError:
            fresh = False
    return refused, allowed, fresh


def _forms(model: str) -> set[str]:
    text = str(model or "")
    return {text, text.split("/", 1)[1]} if "/" in text else {text}


def pick_model(cfg: dict, registry) -> tuple[str | None, str]:
    """(model, where it came from) - or (None, why). `registry` is load_registry's
    triple. A fresh registry answers first: the first `[opencode].models` entry it
    lists as ok/allowed (opencode_agent's model gate admits only the toml list, so
    a registry row outside it could never run). No fresh registry: the toml list's
    first entry. A `scope: refused` model is never picked either way."""
    refused, allowed, fresh = registry
    usable = [m for m in cfg.get("models", ()) if not (_forms(m) & set(refused))]
    if fresh:
        listed = [m for m in usable if _forms(m) & set(allowed)]
        if listed:
            return listed[0], "registry"
        return None, "no [opencode].models entry is listed ok in the fresh registry"
    if usable:
        return usable[0], "toml"
    return None, "every [opencode].models entry is refused"


def _window_percent(reading, name: str):
    try:
        window = reading.windows.get(name)
    except AttributeError:
        return None
    if window is None or window.status != "ok" or window.percent is None:
        return None
    return float(window.percent)


def _pct(value) -> str:
    return "unknown" if value is None else f"{value:g}%"


def usage_gate(cfg: dict, reading) -> str | None:
    """None when every window sits below max_percent (opencode_agent.check_usage),
    else the why-line naming the window that blocks."""
    from agentflow_free.opencode_usage import WINDOW_NAMES
    from agentflow_loop import opencode_agent
    if opencode_agent.check_usage(cfg, reading) is None:
        return None
    limit = cfg.get("max_percent")
    for name in WINDOW_NAMES:
        value = _window_percent(reading, name)
        if value is None:
            return f"usage gate: {name} window unknown (fails closed)"
        if value >= float(limit):
            return f"usage gate: {name} {_pct(value)} >= max_percent {limit:g}"
    return f"usage gate: below max_percent {limit:g} not proven"


def _queued_at(info) -> str:
    for line in getattr(info, "queue_log", ()) or ():
        match = _STAMP_RE.search(str(line))
        if match:
            return match.group(0)
    try:
        return datetime.fromtimestamp(float(info.last_modified)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return ""


def branch_of(row: Row) -> str:
    from directive_queue_mcp import worktree
    return row.branch or worktree.branch_name(row.repo, row.file)


def default_seams(settings) -> SimpleNamespace:
    """The live queue, usage reading, run records and dispatch. Tests pass their own."""
    from directive_queue_mcp import config as queue_config
    from directive_queue_mcp import gates, runner, scanner, store

    def rows():
        cfg = lane_config(settings)
        out = []
        for info in scanner.scan_workspace(queue_config.WORKSPACE_ROOT):
            if not info.has_queue_block or info.explicit_status not in ELIGIBLE_STATUSES:
                continue
            if policy_kind(info.policy) not in cfg["lane_policies"]:
                continue      # opt-in only: a hand-written row is never a candidate
            try:
                state = store.read_state(info.path)
                text = info.path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            out.append(Row(info.repo, info.queue_name, info.path, state.status,
                           state.assigned_to, state.policy, state.execute_on,
                           state.branch, _queued_at(info), text, state))
        return out

    def unmet(row):
        return gates.unmet(row.repo, row.state, queue_config.WORKSPACE_ROOT,
                           gates.default_seams(), file=row.file)

    def live():
        out = []
        for record in runner.last_runs().values():
            try:
                if runner.record_alive(record):
                    out.append(record)
            except Exception:                                            # noqa: BLE001
                continue
        return out

    def usage():
        from agentflow_free.opencode_usage import read_usage
        return read_usage(settings)

    def launch(row, model):
        from directive_queue_mcp import queue_block as qb
        from directive_queue_mcp import service
        if row.status == "Queued":
            return service.approve(row.repo, row.file, actor=qb.POLICY_ACTOR,
                                   lane_kind=LANE, lane_model=model)
        return service.redispatch(row.repo, row.file, actor=DRAIN_ACTOR,
                                  lane_kind=LANE, lane_model=model)

    return SimpleNamespace(
        rows=rows, unmet=unmet, live=live, usage=usage, launch=launch,
        registry=lambda: load_registry(settings.state_dir),
        protected=lambda: frozenset(getattr(settings, "protected", None) or ()))


def _no_run_reason(result: dict) -> str:
    """Why an error-free dispatch answer started no run."""
    if result.get("held"):
        return f"held for: {'; '.join(str(x) for x in result['held'])}"
    if result.get("dispatch") == "deferred":
        return f"dispatch deferred to {result.get('dispatch_on', '?')}"
    return result.get("note") or f"no run started (status {result.get('status', '?')})"


def drain(settings, *, limit: int | None = None, dry_run: bool = False,
          seams=None, out=print) -> int:
    """Launch eligible rows oldest-first, at most max_concurrent opencode runs live
    (and at most `limit` this drain), re-reading usage before every launch. One
    line per launch (only an answer carrying a pid is one; a hold or deferral is
    printed with its reason and takes no slot), then one summary line - which,
    when nothing launched, says why. 0 = ran (launched or not); 1 = every launch attempt was refused."""
    from directive_queue_mcp import runner
    seams = seams or default_seams(settings)
    cfg = lane_config(settings)
    protected = seams.protected()
    rows = sorted(seams.rows(), key=lambda r: (r.queued_at or "9999", r.repo.lower(),
                                               r.file.lower()))
    live = list(seams.live())
    live_lane = sum(1 for rec in live if rec.get("agent") in runner.OPENCODE_AGENTS)
    from directive_queue_mcp import worktree
    busy = set()
    for rec in live:
        try:
            busy.add((str(rec["repo"]).lower(),
                      worktree.branch_name(str(rec["repo"]), str(rec["file"]))))
        except (KeyError, TypeError):
            continue

    ineligible: Counter = Counter()
    eligible: list[Row] = []
    for row in rows:
        why = row_reason(row, cfg, protected, unmet=seams.unmet)
        if why is None and (row.repo.lower(), branch_of(row)) in busy:
            why = f"a live run already holds {branch_of(row)}"
        if why:
            ineligible[why] += 1
        else:
            eligible.append(row)

    slots = max(cfg["max_concurrent"] - live_lane, 0)
    budget = slots if limit is None else min(slots, max(int(limit), 0))
    launched, refused, idle, stop, reading = 0, [], [], None, None
    for row in eligible:
        if launched >= budget:
            if limit is not None and budget < slots:
                stop = f"--limit {limit} reached"
            else:
                stop = (f"concurrency cap: {live_lane + launched} opencode runs live "
                        f"(max_concurrent {cfg['max_concurrent']})")
            break
        reading = seams.usage()                 # every launch, never once per drain
        stop = usage_gate(cfg, reading)
        if stop:
            break
        model, source = pick_model(cfg, seams.registry())
        if model is None:
            stop = f"model: {source}"
            break
        key = (row.repo.lower(), branch_of(row))
        if key in busy:
            continue
        if dry_run:
            out(f"would launch {row.repo}/{row.file} on opencode: model={model} ({source}); "
                f"branch={key[1]}")
            busy.add(key)
            launched += 1
            continue
        result = seams.launch(row, model) or {}
        if not isinstance(result, dict) or result.get("error"):
            why = result.get("error") if isinstance(result, dict) else "no answer"
            refused.append(f"{row.repo}/{row.file}: {why}")
            out(f"refused {row.repo}/{row.file}: {why}")
            continue
        if not result.get("pid"):
            why = _no_run_reason(result)
            idle.append(f"{row.repo}/{row.file}: {why}")
            out(f"not launched {row.repo}/{row.file}: {why}")
            continue
        busy.add(key)
        launched += 1
        out(f"launched {row.repo}/{row.file} on opencode: model={model} ({source}); "
            f"status={result.get('status', '?')}; pid={result['pid']}; "
            f"branch={result.get('branch') or key[1]}")
    weekly = _pct(_window_percent(reading, "weekly")) if reading is not None else "unread"
    verb = "would launch" if dry_run else "launched"
    if launched:
        line = (f"opencode drain: {verb} {launched} of {len(eligible)} eligible "
                f"({sum(ineligible.values())} ineligible); weekly {weekly}")
        if stop:
            line += f"; stopped: {stop}"
        out(line)
        return 0
    if not rows:
        why = ("no Queued/Approved row carries an opted-in Policy "
               f"({', '.join(cfg['lane_policies']) or 'none configured'})")
    elif stop:
        why = stop
    elif refused:
        why = f"every launch refused: {refused[0]}" + (
            f" (+{len(refused) - 1} more)" if len(refused) > 1 else "")
    elif idle:
        why = f"no run started: {idle[0]}" + (
            f" (+{len(idle) - 1} more)" if len(idle) > 1 else "")
    elif not eligible:
        top = "; ".join(f"{reason} ({n})" for reason, n in ineligible.most_common(3))
        why = f"all {len(rows)} candidate rows ineligible: {top}"
    else:
        why = "nothing to launch"
    out(f"opencode drain: {verb} none of {len(eligible)} eligible - {why}; weekly {weekly}")
    return 1 if refused and not stop else 0


def _ledger_rows(settings) -> list[dict]:
    try:
        lines = Path(settings.ledger_file).read_text(encoding="utf-8").splitlines()
    except (OSError, AttributeError, TypeError):
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def runs_today(rows, *, today: str) -> Counter:
    """Opencode runs per repo on `today` (YYYY-MM-DD), off the ledger rows
    opencode_agent._record appends (agent "opencode", task "<repo>/<branch>")."""
    counts: Counter = Counter()
    for row in rows:
        if row.get("agent") != LANE or not str(row.get("ts", "")).startswith(today):
            continue
        repo = str(row.get("task") or "?").split("/", 1)[0] or "?"
        counts[repo] += 1
    return counts


def usage_line(settings, *, usage_fn=None, rows=None, now=None) -> str | None:
    """`opencode: 3 runs today (AgentFlow 2, RFDGameStudio 1); weekly 22%` - None
    while the lane is off, so the beat grows the line only once it is open."""
    cfg = lane_config(settings)
    if cfg.get("enabled") is not True:
        return None
    today = (now or datetime.now()).strftime("%Y-%m-%d")
    counts = runs_today(_ledger_rows(settings) if rows is None else rows, today=today)
    if usage_fn is None:
        from agentflow_free.opencode_usage import read_usage as usage_fn
    reading = usage_fn(settings)
    total = sum(counts.values())
    per_repo = ", ".join(f"{repo} {n}" for repo, n in
                         sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower())))
    line = f"opencode: {total} run{'' if total == 1 else 's'} today"
    if per_repo:
        line += f" ({per_repo})"
    return line + f"; weekly {_pct(_window_percent(reading, 'weekly'))}"


def run_seams() -> SimpleNamespace:
    """git and the queue write for a dispatched run's report. Tests pass their own."""
    import subprocess

    def git(cwd, *args):
        from agentflow_loop import free_run, repo_env
        result = subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
            creationflags=free_run._NO_WINDOW, env=repo_env.clean_env(cwd))
        return result.returncode, (result.stdout or "") + (result.stderr or "")

    def set_status(repo, filename, status, expected_status, *, branch=None, note=None):
        from directive_queue_mcp import service
        return service.set_status(repo, filename, status, expected_status,
                                  branch=branch, note=note, actor=LANE)

    return SimpleNamespace(git=git, set_status=set_status)


def run_repo(settings, worktree, seams) -> str | None:
    """The live checkout's name for a dispatched worktree: opencode_agent_guard's
    reading first, then git's common dir."""
    from agentflow_loop import opencode_agent_guard
    found = opencode_agent_guard.resolve_worktree(settings, worktree)
    if found is not None:
        return found[2]
    rc, out = seams.git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common = (out or "").strip().splitlines()[-1:] if rc == 0 else []
    return Path(common[0]).parent.name if common else None


def start_dispatched(worktree, seams) -> tuple[str, str]:
    """(branch, head before the run) for a dispatched run's report."""
    rc, out = seams.git(worktree, "branch", "--show-current")
    branch = (out or "").strip() if rc == 0 else ""
    rc, out = seams.git(worktree, "rev-parse", "HEAD")
    return branch, ((out or "").strip() if rc == 0 else "")


def finish_dispatched(settings, worktree, filename: str, result, *, branch: str,
                      head_before: str, seams, out=print) -> int:
    """The dispatched-mode tail of `agentflow opencode run --directive`: the row
    goes to Review when the opencode run committed on its branch, else Blocked
    with the reason. Harness-side, after the opencode process has exited: any
    edits it left uncommitted become one commit, and the branch is published
    with the same `git push -u origin <branch>` every wrapper lane uses, so the
    existing verify + merge pipeline reads its head. The opencode process itself
    never pushes - its denies refuse it."""
    from agentflow_loop import free_run, opencode_agent
    repo = run_repo(settings, worktree, seams)
    if not repo:
        out("opencode: cannot tell which repo this worktree belongs to; status not written")
        return 2

    def report(status, note):
        answer = seams.set_status(repo, filename, status, "In progress",
                                  branch=branch or None, note=note[:300]) or {}
        if isinstance(answer, dict) and answer.get("error"):
            out(f"opencode: queue write {status} failed: {answer['error']}")
        return 0 if status == "Review" else 1

    if not result.ok:
        kind = "refused" if opencode_agent.refused(result) else "failed"
        return report("Blocked", f"opencode: {kind} {result.reason}; model "
                                 f"{result.model or 'default'}; {result.seconds:.0f}s; "
                                 f"{free_run._tail(result.output_tail, 2)}".rstrip("; "))
    if not branch:
        return report("Blocked", "opencode: the worktree is not on a branch")
    rc, status_out = seams.git(worktree, "status", "--porcelain", "--", ".",
                               ":(exclude).devin-scratch")
    if rc == 0 and (status_out or "").strip():
        seams.git(worktree, "add", "-A", "--", ".", ":(exclude).devin-scratch")
        crc, cout = seams.git(worktree, "commit", "-m", f"opencode: edits for {filename}")
        if crc != 0:
            return report("Blocked", f"opencode: could not commit the run's edits: "
                                     f"{free_run._tail(cout)}")
    commits = free_run._commits_since(seams, Path(worktree), head_before)
    if commits == 0:
        return report("Blocked", "opencode: run finished but the branch carries no new commits")
    rc, push_out = seams.git(worktree, "push", "-u", "origin", branch)
    if rc != 0:
        return report("Blocked", f"opencode: push failed: {free_run._tail(push_out)}")
    return report("Review", f"opencode: model {result.model}; {commits} commits; "
                            f"{result.seconds:.0f}s; usage {_pct(result.percent_before)} -> "
                            f"{_pct(result.percent_after)}")
