"""Eval phase 3: run a configuration on eval tasks, k trials each, graded by the hidden check.

docs/superpowers/specs/2026-09-24-eval-framework.md, "Phase 3". One trial:

1. **Isolated checkout.** A fresh repo fetched `--depth 1` at the task's `base_commit`: one
   commit, no history, no remote. The run cannot `git log` its way to the merged solution
   (SWE-bench's contamination lesson), and it never touches the live checkout or queue.
   The source checkout's dependency folders are linked in the way a dispatch worktree's are.
2. **The run.** The task's `directive.md` plus a fixed preamble, launched through the queue's
   own `build_command` / `launch` (and, for Devin, the same per-run permission config a
   dispatch gets), so the eval measures what production does. Wall clock is capped.
3. **Grading - the outcome, not the path** (Anthropic, "Demystifying evals"). The run never
   saw `check.toml` or `test.patch`. Afterwards the test files are reset to the base, the
   hidden `test.patch` is applied, and the check command runs: resolved = every
   fail_to_pass and every pass_to_pass test PASSED (SWE-bench's definition).
4. **The record.** One `evals.jsonl` line per trial - Inspect's one-log-per-sample shape:
   task, config, trial, resolved, f2p/p2p counts, minutes, credits, exit, note, log path.

Spend is bounded before anything starts (D1, Robert 2026-09-24: 10%): a PAID Devin
configuration gets [eval] share (default 10%; 1.0 or "none" lifts the eval cap) of
the [budget] Devin daily ceilings - max_runs_per_day, max_minutes_per_day and, when
configured, max_credits_per_day (Spend_Ceiling: the metered spend ceiling, the one
that matches what Devin bills) - counted from today's paid eval trials, and each
trial's wall clock is capped at the minutes left. A model the models catalog marks
free (swe-2-*) is exempt by definition: it never consumes the allowance.
`--max-credits` is an extra ceiling on top; with no daily ceiling configured it is
required on a paid config.
"""

from __future__ import annotations

import contextlib
import json
import re
import secrets
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from agentflow_loop import eval_cost, eval_tasks, verify
from directive_queue_mcp import runner
from directive_queue_mcp.runner import ENVIRONMENT_FACTS, NO_SERVERS_RULE, PROBE_RULE

EVALS_FILE = "evals.jsonl"
DEFAULT_TIMEOUT_MINUTES = 60.0
POLL_SECONDS = 10.0

# Eval trials run in a throwaway one-commit checkout with no remote, no push
# grant and no queue - the blast radius of a wide exec grant is the worktree.
# Dispatches keep the refusal posture; only eval configs get these.
EVAL_EXTRA_ALLOW = (
    "Exec(uv run python)",
    "Exec(uv run pip)",
    "Fetch(domain:*)",
)

# The eval preamble gets its own environment line: ENVIRONMENT_FACTS' "refused,
# and the run ends" is true for dispatches but false once EVAL_EXTRA_ALLOW is in
# the config (2026-09-29: 4 of 5 infra-lost trials died on probe refusals the
# preamble itself told the model to stop after).
EVAL_ENVIRONMENT_FACTS = (
    "The environment is ready: the repo's Python (3.12, via uv) and every "
    "dependency in its lock file are already installed in this worktree. Version "
    "and package probes work but are usually wasted effort - start the task."
)

_PREAMBLE_TAIL = (
    " Commit your work with plain single-line `git commit -m` messages. There is no "
    "remote: do not push, and do not look for one. Stop when the task is done. "
    + NO_SERVERS_RULE + " " + EVAL_ENVIRONMENT_FACTS + " " + PROBE_RULE + " "
    "There is no directive queue in this checkout: if a command is refused, stop; do not "
    "look for the queue tools or another route.\n\n---\n\n")

PREAMBLE = (
    "You are working in a fresh checkout of the repository at the commit the task starts "
    "from. Do the task below in this directory. Run the repo's own tests as you work."
    + _PREAMBLE_TAIL)

# A role task (task.toml role != "feature": review-verdict, failure-triage,
# small-fix, text-drafting, lint-fix) is judged on its answer, not a patch -
# telling it to run the repo's tests is a wrong instruction for the role and
# burns the trial's clock (send-back nit, 2026-09-27). Same preamble otherwise.
ROLE_PREAMBLE = (
    "You are working in a fresh checkout of the repository at the commit the task starts "
    "from. Do the task below in this directory."
    + _PREAMBLE_TAIL)


class RunError(Exception):
    """Refused before anything was spawned."""


@dataclass(frozen=True)
class Config:
    """The eval spec's configuration axis: agent x model x agent type x persona
    (2026-09-25, personas enter evals). Empty slots parse as None, so
    `devin::builder:steady-builder` is devin's default model as builder+persona."""
    agent: str
    model: str | None = None
    type: str | None = None
    persona: str | None = None

    @classmethod
    def parse(cls, text: str) -> "Config":
        parts = str(text).split(":")
        if not parts[0] or len(parts) > 4:
            raise RunError("--config is agent[:model[:type[:persona]]], e.g. devin:swe-1.5 "
                           "or devin:swe-1.5:builder:steady-builder")
        agent, model, typ, persona = (parts + [""] * 4)[:4]
        return cls(agent, model or None, typ or None, persona or None)

    def __str__(self) -> str:
        out = self.agent
        if self.model is not None or self.type or self.persona:
            out += f":{self.model or ''}"
        if self.type is not None or self.persona:
            out += f":{self.type or ''}"
        if self.persona:
            out += f":{self.persona}"
        return out


def _compose(cfg: Config) -> str:
    """The type/persona preamble a dispatch of this config would carry - the eval
    measures what production runs. A hold (bad type, missing persona) refuses the
    config; an unavailable catalog returns the plain prompt, as dispatch does."""
    from agentflow_loop.config import REPO_ROOT
    from directive_queue_mcp import agent_types
    typed = agent_types.compose(cfg.agent, cfg.type, cfg.persona, Path(REPO_ROOT))
    if typed.hold:
        raise RunError(typed.hold)
    return typed.preamble


def free_lane_models(settings) -> set[str]:
    """Every model name the free lane may legitimately serve - the existing
    config, not a new list: [free] code_models in aider's provider/slug form,
    every [free.models] slug (a flat string or the values of a per-kind table)
    added both bare and "<provider>/" prefixed, and the [agents] free_pools
    spec strings. When [free] providers is set, entries naming a provider it
    does not list are dropped (a paused provider is off the lane) - except
    `:free` slugs, which name a free pool wherever they appear."""
    free = getattr(settings, "free", None) or {}
    providers = free.get("providers") or []
    if isinstance(providers, str):
        providers = [providers]
    providers = {str(p) for p in providers}
    out: set[str] = set()
    for m in free.get("code_models") or []:
        m = str(m).strip()
        if m:
            out.add(m)
    models = free.get("models") or {}
    if isinstance(models, dict):
        for provider, value in models.items():
            values = value.values() if isinstance(value, dict) else [value]
            for slug in values:
                slug = str(slug).strip()
                if slug:
                    out.add(slug)
                    out.add(f"{provider}/{slug}")
    try:
        from agentflow_agents.runner import free_specs
        out |= {str(s) for s in free_specs(settings)}
    except Exception:                                                    # noqa: BLE001
        pass
    if providers:
        out = {m for m in out
               if m.split("/", 1)[0] in providers or m.endswith(":free")}
    return out


def check_free_model(settings, model: str) -> str | None:
    """None when `model` may run on the free lane, else the refusal message.
    A `:free` suffix is the lane's own marker (always allowed); anything else
    must already be named by the install's free config - an unknown
    `gemini/...` model is therefore refused (2026-09-29: the eval runner
    launched the paid-only gemini/gemini-pro-latest and burned four trials on
    billing errors)."""
    model = str(model or "").strip()
    if model.endswith(":free"):
        return None
    allowed = free_lane_models(settings)
    if model in allowed:
        return None
    return (f"model {model!r} is not on the free lane (allowed: {sorted(allowed)}); "
            "add it to [free] code_models only if it is genuinely free")


# The claude lanes an eval config may measure - the cheap end of CLAUDE_LANES.
# opus/fable are exactly the expensive models this lane exists to compare the
# cheap ones against, so a config naming either is refused (send-back nit,
# 2026-09-27).
CLAUDE_EVAL_LANES = ("haiku", "sonnet")


def check_claude_eval_lane(cfg: Config) -> str | None:
    """None when a claude eval config may run, else the refusal message. Only
    CLAUDE_EVAL_LANES may be named - by lane name or listed slug alike
    (claude_lane_for maps both back to the lane). A bare `claude` (no model) or
    an unlisted literal slug still passes - the slug is resolved or passed
    through raw at launch, as before."""
    if not (cfg.agent.startswith("claude") and cfg.model):
        return None
    from directive_queue_mcp import config as qconfig
    lane = qconfig.claude_lane_for(cfg.model)
    if lane is None or lane in CLAUDE_EVAL_LANES:
        return None
    return (f"claude:{cfg.model}: eval configs are restricted to the cheap lanes "
            f"{list(CLAUDE_EVAL_LANES)} ({lane!r} is one of the models the eval "
            "exists to beat)")


def _aider_model(cfg: Config, settings) -> str:
    """The model an aider eval runs: cfg.model, else the first [free]
    code_models entry (the fallback the launch path has always used) - hoisted
    so main() can refuse a paid model before any task is checked out."""
    free = getattr(settings, "free", None) or {}
    models = [str(m).strip() for m in (free.get("code_models") or []) if str(m).strip()]
    model = cfg.model or (models[0] if models else None)
    if model is None:
        raise RunError("an aider eval config needs a model: --config aider:<model> "
                       "(or a first [free] code_models entry)")
    return model


def _default_launch(cfg: Config, text: str, workdir: Path, log_path: Path):
    if cfg.agent == "free":
        return _native_free_launch(cfg, text, workdir, log_path)
    if cfg.agent in runner.FREE_AGENTS:
        return _aider_launch(cfg, text, workdir, log_path)
    if cfg.agent in runner.ANTIGRAVITY_AGENTS:
        return _antigravity_launch(cfg, text, workdir, log_path)
    refused = check_claude_eval_lane(cfg)
    if refused:
        raise RunError(refused)
    cli = runner.resolve_cli(cfg.agent)
    devin_config = None
    if cfg.agent in runner.DEVIN_AGENTS:
        devin_config = runner.write_devin_config(log_path.with_suffix(".devin.json"), workdir,
                                                 extra_allow=EVAL_EXTRA_ALLOW)
    model = cfg.model
    prompt = _compose(cfg) + text
    if cfg.agent.startswith("claude") and cfg.model:
        from directive_queue_mcp import config as qconfig
        model = qconfig.claude_slug_for(cfg.model) or cfg.model
        if check_free_model(_settings(), model) is None:
            # A free-pool spec leaves through `claude -p`, not client.ask: the
            # secrets scrub runs here, over the whole composed prompt (the
            # type/persona preamble included - the coverage _aider_launch has).
            from agentflow_loop import free_egress
            prompt = free_egress.egress_text(prompt, _settings())
    command = runner.build_command(cfg.agent, cli, prompt, None, devin_config,
                                   model=model)
    if cfg.agent.startswith("claude"):
        # --output-format json is what makes a claude trial's tokens knowable - appended
        # here, after build_command, so only eval runs get the envelope (dispatch logs stay
        # plain text; runner.py is deliberately untouched).
        command = [*command, "--output-format", "json"]
    return runner.launch(command, workdir, log_path)


def _repo_scope(repo):
    """The usage-row repo label for a trial's free-lane asks - the launch seam's
    fixed signature cannot carry it, so it rides call_meta's contextvar. A
    no-op context when agentflow_free is absent or the import fails."""
    try:
        from agentflow_free import call_meta
        return call_meta.repo_scope(repo)
    except Exception:                                       # noqa: BLE001
        return contextlib.nullcontext()


class _DoneProcess:
    """A `_default_launch` return value for a call that already finished (ask() blocks) -
    `run_trial`'s poll loop needs only these two methods."""
    def __init__(self, code: int):
        self._code = code

    def poll(self):
        return self._code

    def kill(self):
        pass


def _native_free_launch(cfg: Config, text: str, workdir: Path, log_path: Path):
    """A `free:<provider>` eval trial: one call to agentflow_free.client.ask, forced to the
    named provider only (an eval config must measure THAT model, not whichever one the
    lane's ordered fallback would have picked). Writes the answer into the trial's own
    checkout (a role suite's check.command reads it from there) and a usage sidecar
    run_trial reads back for tokens_in/tokens_out/cached_in."""
    from agentflow_free import client
    from agentflow_loop import doctor
    settings = _settings()
    free = getattr(settings, "free", None) or {}
    provider = cfg.model
    if not provider:
        raise RunError("a free eval config needs a provider: "
                       "--config free:<gemini|groq|openrouter>")
    models = free.get("models") or {}
    if provider not in models:
        raise RunError(f"free:{provider}: no [free.models].{provider} configured")
    lane_cfg = {"providers": [provider], "models": {provider: models[provider]},
                "limits": free.get("limits") or {}}
    # client.ask applies the egress scrub itself; this pass is the eval
    # boundary's own - the trial prompt is scrubbed on the way in, identically
    # to the aider/claude-spec launches that never see client.ask.
    from agentflow_loop import free_egress
    text = free_egress.egress_text(text, settings)
    ok, answer, meta = client.ask(lane_cfg, text, kind="eval", settings=settings,
                                  read_secret=doctor.read_secret)
    (workdir / ".devin-scratch").mkdir(parents=True, exist_ok=True)
    (workdir / ".devin-scratch" / "free-answer.txt").write_text(answer or "", encoding="utf-8")
    log_path.parent.mkdir(parents=True, exist_ok=True)   # runner.launch's own mkdir, minus the spawn
    sidecar = log_path.with_suffix(".free.json")
    sidecar.write_text(json.dumps({"ok": ok, **meta, "scrubbed": True}),
                       encoding="utf-8")
    log_path.write_text(answer if ok else f"free:{provider} failed: {answer}", encoding="utf-8")
    return _DoneProcess(0)


def _aider_launch(cfg: Config, text: str, workdir: Path, log_path: Path):
    """An `aider:<model>` trial: one aider run on the config's model inside the
    trial's isolated checkout. The message-file write and the argv are
    free_run's shared pieces (the AIDER_FLAGS safety contract lives only there);
    the process is runner.launch's Popen, the same isolation and log capture a
    devin/claude trial gets. It never touches the free lane's queue reporting -
    no set_status, no mailbox, no push."""
    from agentflow_loop import free_egress, free_run
    from directive_queue_mcp import runner
    settings = _settings()
    model = _aider_model(cfg, settings)
    refused = check_free_model(settings, model)
    if refused:
        raise RunError(refused)
    free = getattr(settings, "free", None) or {}
    aider_bin = str(free.get("aider_bin") or "aider")
    aider = shutil.which(aider_bin)
    if aider is None:
        raise RunError(f"aider binary not found: {aider_bin!r} ([free] aider_bin)")
    # Aider reads this file and sends it to free models itself - client.ask
    # never sees it, so the secrets scrub runs here, before the write.
    message = free_run.write_message(workdir / ".devin-scratch" / "eval-message.md",
                                     free_egress.egress_text(_compose(cfg) + text, settings))
    argv = free_run.aider_argv(aider, model, message)
    env = {**free_run._key_values(settings), "PYTHONIOENCODING": "utf-8"}
    return runner.launch(argv, workdir, log_path, extra_env=env)


def _antigravity_launch(cfg: Config, text: str, workdir: Path, log_path: Path):
    """An `antigravity[:model]` trial: one `agy -p` run on the config's model inside
    the trial's isolated checkout. The argv is antigravity_run's own contract
    (GEMINI_AGY_ARGS lives only there); the process is runner.launch's Popen, the
    same isolation and log capture every trial gets. No queue reporting - no
    set_status, no push. The trial deadline in run_trial is the kill path here.
    An over-long prompt is refused before launch, the same Windows command-line
    cap the dispatch wrapper Blocks on."""
    from agentflow_loop import antigravity_run, free_egress
    from directive_queue_mcp import config as qconfig, runner
    agy = shutil.which(qconfig.antigravity_cli_path() or "agy")
    if agy is None:
        raise RunError("antigravity CLI (agy) not found ([cli] antigravity / ANTIGRAVITY_CLI_PATH)")
    # agy is handed the message text and sends it to the model itself -
    # client.ask never sees it, so the secrets scrub runs here, before the
    # write (the same exposure class as the aider message file).
    message = antigravity_run.write_message_for_eval(
        workdir / ".devin-scratch" / "eval-message.md",
        free_egress.egress_text(_compose(cfg) + text, _settings()))
    argv = antigravity_run.agy_argv(agy, str(message.read_text(encoding="utf-8")),
                                    model=cfg.model)
    too_long = antigravity_run.argv_overflow(argv)
    if too_long:
        raise RunError(antigravity_run.too_long_note(too_long))
    env = {"PYTHONIOENCODING": "utf-8"}
    return runner.launch(argv, workdir, log_path, extra_env=env)


def _default_sessions(workdir: Path) -> list:
    try:
        from devin_cli_mcp import registry
        return registry.sessions_for(workdir)
    except Exception:                                                    # noqa: BLE001
        return []


def _default_refusals(session_id: str) -> list[str]:
    try:
        from devin_cli_mcp import registry
        return registry.refusal_lines(session_id)
    except Exception:                                                    # noqa: BLE001
        return []


@dataclass
class Seams:
    """Everything that touches the world, so tests never spawn a model."""
    launch: object = _default_launch
    sessions: object = _default_sessions
    refusals: object = _default_refusals
    devin_quota: object = eval_cost.devin_quota
    plan_window: object = eval_cost.plan_window
    catalog: object = eval_cost.catalog
    install: object = eval_cost.install
    wall: object = eval_cost.now         # wall clock - plan_window's timestamps
    git: object = verify._git
    run: object = verify._run
    prepare: object = verify._prepare
    cleanup: object = verify._cleanup
    clock: object = time.monotonic
    sleep: object = time.sleep


@dataclass
class Trial:
    task: str
    config: str
    trial: int
    under: str = ""                       # template:<name> trials: the gated_under config
    pin: str = ""                         # template trials: the pin digest resume/gate keys on
    resolved: bool = False
    f2p: list = field(default_factory=lambda: [0, 0])     # [passed, total]
    p2p: list = field(default_factory=lambda: [0, 0])
    minutes: float = 0.0
    limit_minutes: float = 0.0    # the wall-clock cap this trial ran under
    credits: float = 0.0
    acu: float = 0.0
    usd_marginal: float | None = None
    quota_pct: float | None = None
    tokens_in: int | None = None          # from the claude envelope / free provider's usage
    tokens_out: int | None = None
    cached_in: int | None = None          # reported separately, never folded into tokens_in
    role: str = "feature"                 # the task's role (eval_tasks.load's default)
    install: str | None = None
    account_label: str | None = None
    exit: int | None = None
    note: str = ""
    refused: int = 0
    log: str = ""
    ts: str = ""


def checkout(source_repo: Path, base_commit: str, where: Path, git) -> None:
    """A one-commit repo at `base_commit`: no history to find the answer in, no remote."""
    where.mkdir(parents=True)
    for args in (("init", "-q"),
                 ("fetch", "-q", "--depth", "1", Path(source_repo).resolve().as_uri(), base_commit),
                 ("checkout", "-q", "--detach", "FETCH_HEAD"),
                 ("config", "user.name", "agentflow-eval"),
                 ("config", "user.email", "eval@agentflow.invalid")):
        code, out = git(where, *args)
        if code != 0:
            raise RunError(f"could not check out {base_commit[:7]}: {out.strip()[:200]}")


def grade(workdir: Path, task: dict, seams: Seams, timeout: int = 1800) -> tuple[dict, str]:
    """Reset the test files to the base, apply the hidden test.patch, run the check."""
    check = task["check"]
    tests = list(check.get("test_files", []))
    git = seams.git
    for f in tests:                         # the run may have edited them; the base decides
        code, _ = git(workdir, "checkout", task["base_commit"], "--", f)
        if code != 0:
            (Path(workdir) / f).unlink(missing_ok=True)   # a file the task's tests add
    patch_text = (Path(task["_dir"]) / check.get("test_patch", "test.patch")).read_text(
        encoding="utf-8")
    note = ""
    try:
        eval_tasks._apply(workdir, patch_text, git, "test")
    except eval_tasks.HarvestError as exc:
        note = str(exc)
    cmd = check["command"].format(files=" ".join(tests))
    _, out = seams.run(cmd, workdir, timeout)
    return eval_tasks.parse_results(out), note


def _score(trial: Trial, results: dict, check: dict) -> None:
    f2p, p2p = check.get("fail_to_pass", []), check.get("pass_to_pass", [])
    trial.f2p = [sum(results.get(t) == "PASSED" for t in f2p), len(f2p)]
    trial.p2p = [sum(results.get(t) == "PASSED" for t in p2p), len(p2p)]
    trial.resolved = bool(f2p) and trial.f2p[0] == len(f2p) and trial.p2p[0] == len(p2p)


#: A provider billing/quota error means the model never really ran - the trial
#: is infra, not a capability miss (2026-09-29: aider:gemini/gemini-pro-latest
#: trials scored "unresolved" on "prepayment credits are depleted"). The
#: patterns are deliberately specific: a bare "billing" or a bare 429 is not
#: enough - the line must tie billing/quota language to a real failure.
BILLING_MARKERS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"prepayment credits",
    r"credits are depleted",
    r"insufficient[_ ]quota",
    r"exceeded your current quota",
    r"billing.{0,40}(error|required|disabled|not enabled)",
    r"\b429\b.{0,80}(quota|rate)",
    r"RESOURCE_EXHAUSTED",
    r"payment required",
))


def scan_log_for_billing(log_path) -> str | None:
    """The first billing/quota error line in a trial log (stripped, cut to 200
    chars), or None - also when the file is missing or unreadable."""
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if any(p.search(line) for p in BILLING_MARKERS):
            return line.strip()[:200]
    return None


# ---- per-runner cost capture -----------------------------------------------------------
# evals.jsonl's economics fields (model-economics spec §3) are filled from
# eval_cost.py: usd_marginal is the trial's token cost at the model's listed
# price, quota_pct the share of the account's plan window it consumed, and
# install/account_label pin which account paid.

def _stamp_limit(log_path: Path, timeout_minutes: float) -> None:
    """First line of the trial log records the cap that was in force, so a
    "timed out after N" note is auditable against it (2026-09-29: a 30-minute
    trial ran under a silent --timeout override; nothing recorded the value).
    Written after the process ends - launch() opens the log "w", so an earlier
    stamp would be truncated, and a running child writes at stale offsets."""
    try:
        body = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        body = ""
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(f"# limit_minutes {timeout_minutes:g}\n{body}", encoding="utf-8")
    except OSError:
        pass


def _template_resolved(cfg: Config, state_dir):
    """The resolved candidate for a `template:<name>` eval config, else None -
    the pinned template + prompt text and the gated_under launch config a
    trial is dispatched under. A non-template config keeps reading the live
    files and resolves to nothing."""
    if cfg.agent != "template":
        return None
    if not cfg.model:
        raise RunError("a template eval config names a candidate: "
                       "--config template:<name> (or template:live)")
    from agentflow_loop import template_candidates
    try:
        return template_candidates.resolve(state_dir, cfg.model)
    except template_candidates.CandidateError as exc:
        raise RunError(str(exc))


def run_trial(task: dict, cfg: Config, n: int, source_repo: Path, out_dir: Path, *,
              seams: Seams, timeout_minutes: float = DEFAULT_TIMEOUT_MINUTES,
              keep: bool = False, template=None) -> Trial:
    launch_cfg = cfg if template is None else Config.parse(template.gated_under or "")
    trial = Trial(task=task["id"], config=str(cfg), trial=n,
                  under="" if template is None else str(launch_cfg),
                  pin="" if template is None else template.pin,
                  limit_minutes=timeout_minutes,
                  role=task.get("role") or "feature",
                  ts=datetime.now().astimezone().isoformat(timespec="seconds"))
    tag = f"{task['id']}_{re.sub(r'[^A-Za-z0-9._-]', '_', str(cfg))}_{n}_{secrets.token_hex(3)}"
    # A sibling of the source repo, never under TMPDIR - checkout()'s fetch must
    # not cross the dispatched env's basetemp/TMPDIR boundary.
    workdir = Path(tempfile.mkdtemp(prefix="agentflow-eval-run-",
                                    dir=Path(source_repo).resolve().parent)) / "repo"
    log_path = Path(out_dir) / "logs" / f"{tag}.log"
    trial.log = str(log_path)
    devin = launch_cfg.agent.startswith("devin")
    claude = launch_cfg.agent.startswith("claude")
    aider = launch_cfg.agent.startswith("aider")
    free = launch_cfg.agent == "free"
    started = seams.clock()
    try:
        checkout(source_repo, task["base_commit"], workdir, seams.git)
        if seams.prepare is not None:
            seams.prepare(source_repo, workdir)
        if template is not None:
            # The pinned candidate file stands in for the live template inside
            # the throwaway checkout - the live file itself is never written.
            dest = workdir / template.template_relpath
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(template.template_text, encoding="utf-8")
        # The trial's cost fences sit around the launch only - a Devin quota
        # pair and the wall-clock span the Claude plan windows are read against.
        quota_before = seams.devin_quota() if devin else None
        wall_start = seams.wall()
        preamble = PREAMBLE if trial.role == "feature" else ROLE_PREAMBLE
        if template is not None and template.prompt_text:
            preamble = template.prompt_text
        with _repo_scope(Path(source_repo).resolve().name):
            process = seams.launch(launch_cfg, preamble + task["directive"],
                                   workdir, log_path)
        deadline = started + timeout_minutes * 60
        while process.poll() is None:
            if seams.clock() >= deadline:
                trial.note = f"timed out after {timeout_minutes:g} min"
                try:
                    process.kill()
                except OSError:
                    pass
                break
            seams.sleep(POLL_SECONDS)
        wall_end = seams.wall()
        quota_after = seams.devin_quota() if devin else None
        trial.exit = process.poll()
        _stamp_limit(log_path, timeout_minutes)
        trial.minutes = round(max(0.0, seams.clock() - started) / 60, 2)
        found = list(seams.sessions(workdir) or ())
        newest = None
        if found:
            newest = max(found, key=lambda s: getattr(s, "last_activity", 0))
            trial.credits = round(float(getattr(newest, "credits", 0) or 0), 4)
            trial.acu = round(float(getattr(newest, "acu", 0) or 0), 4)
            lines = list(seams.refusals(newest.id) or ())
            trial.refused = len(lines)
            if lines:
                trial.note = f"refused: {lines[0][:200]}"
        trial.install = seams.install()
        trial.account_label = eval_cost.ACCOUNT_LABELS.get(trial.install or "", "unknown")
        if devin:
            trial.quota_pct = eval_cost.quota_delta(quota_before, quota_after)
            if newest is not None:
                trial.usd_marginal = eval_cost.devin_marginal(
                    newest, launch_cfg.model, seams.catalog())
        elif claude:
            trial.usd_marginal = 0.0          # a Max/Pro subscription: no per-token marginal
            trial.quota_pct = seams.plan_window(wall_start, wall_end)
            trial.tokens_in, trial.tokens_out, trial.cached_in = eval_cost.claude_usage(
                runner.log_tail(log_path, limit=200_000))
        elif aider:
            trial.usd_marginal = eval_cost.aider_marginal(log_path)
        elif launch_cfg.agent.startswith("antigravity"):
            from agentflow_loop import antigravity_run
            trial.usd_marginal = None  # confirm at install: agy has no documented
            # per-call cost API; do not fabricate a number, and do not reuse aider's
            # log-scraping approach without a confirmed cost line to scrape.
            try:
                payload = antigravity_run.parse_result(
                    Path(log_path).read_text(encoding="utf-8", errors="replace"))
            except OSError:
                payload = None
            usage = (payload or {}).get("usage") or {}
            trial.tokens_in = usage.get("input_tokens")
            out_t, think = usage.get("output_tokens"), usage.get("thinking_tokens")
            trial.tokens_out = ((out_t or 0) + (think or 0)
                                if (out_t is not None or think is not None) else None)
        elif free:
            try:
                meta = json.loads(log_path.with_suffix(".free.json")
                                  .read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}
            trial.tokens_in = meta.get("tokens_in")
            trial.tokens_out = meta.get("tokens_out")
            trial.cached_in = meta.get("cached_in")
            # A genuinely free answer is exactly 0.0; a call that never got one (a budget
            # gate refusal, a 429) measured nothing and stays None - unknown is not free.
            trial.usd_marginal = 0.0 if meta.get("ok") else None
        billing = scan_log_for_billing(log_path) if aider else None
        results, note = grade(workdir, task, seams)
        _score(trial, results, task["check"])
        if billing and not trial.resolved:
            # The provider refused over billing/quota: the model never really
            # ran, so the trial is infra (never "unresolved"). The "billing:"
            # note leads every other note so eval_stats' marker alone
            # classifies it, and refused >= 1 belts-and-braceses the same
            # outcome through the existing refused>0 rule. A resolved trial is
            # never flipped.
            trial.refused = max(trial.refused, 1)
            trial.note = "; ".join(
                x for x in (f"billing: {billing}", trial.note, note) if x)
        else:
            trial.note = "; ".join(x for x in (trial.note, note) if x)
    finally:
        if seams.cleanup is not None and workdir.exists():
            seams.cleanup(workdir)
        if not keep:
            # A still-open handle from the just-killed child, antivirus indexing or
            # a locked .git object can fail the removal - retry briefly, then say so
            # on stderr instead of leaking an empty agentflow-eval-run-* dir silently.
            for attempt in range(3):
                try:
                    shutil.rmtree(workdir.parent)
                    break
                except OSError as exc:
                    if attempt == 2:
                        print(f"eval: could not remove {workdir.parent}: {exc}",
                              file=sys.stderr)
                    else:
                        time.sleep(0.2 * (attempt + 1))
    return trial


def append(path: Path, trial: Trial) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(trial.__dict__) + "\n")


# D1 (Robert, 2026-09-24): evals get a share of the Devin daily ceilings -
# 10% by default; the [eval] share knob retunes it (Eval_Allowance_Paid_Only:
# evals carry no cap of their own unless the install asks for one).
EVAL_SHARE = 0.10


def parse_share(value) -> float | None:
    """One [eval] share value: a number in (0, 1] - the fraction of the Devin
    daily ceilings evals may consume - or the string "none" for no eval cap at
    all (returned as None). Anything else raises ValueError; both readers key
    off it (config.load's doctor warning, eval_share's quiet fallback)."""
    if isinstance(value, str):
        if value.strip().lower() == "none":
            return None
    elif not isinstance(value, bool) and isinstance(value, (int, float)) \
            and 0 < float(value) <= 1.0:
        return float(value)
    raise ValueError(f"[eval] share must be a number in (0, 1] or \"none\", "
                     f"got {value!r}")


def eval_share(settings) -> float | None:
    """This install's [eval] share: EVAL_SHARE when the key or section is
    absent (nothing changes on merge), parse_share's answer when set - None
    ("none") means no eval-specific cap. A bad value falls back to EVAL_SHARE;
    config.load already emitted the doctor warning, so this stays quiet."""
    section = getattr(settings, "eval", None) or {}
    try:
        return parse_share(section["share"]) if "share" in section else EVAL_SHARE
    except (TypeError, ValueError):
        return EVAL_SHARE


def paid_devin(cfg: Config | None, catalog) -> bool:
    """Is this devin eval config paid? Only the models catalog can prove a
    variant free (Variant.free from `devin models list` - the registry's own
    price signal, the same one eval_cost.devin_marginal reads). A missing
    catalog, an unlisted model and a bare `devin` (the account default, which
    is paid) all fail closed to paid - the allowance protects paid spend, so
    it never assumes free."""
    if cfg is None or not cfg.agent.startswith("devin"):
        return False
    variant = catalog.variant(cfg.model) if catalog is not None and cfg.model else None
    return not (variant is not None and variant.free)


@dataclass(frozen=True)
class Allowance:
    """Today's Devin eval allowance: [eval] share of [budget] max_runs_per_day,
    max_minutes_per_day and max_credits_per_day, less what today's PAID eval
    trials already used. share None ("none") is deliberately no eval-specific
    cap: every field stays None."""
    runs: int | None               # None = that ceiling is not configured
    minutes: float | None
    credits: float | None = None
    share: float | None = EVAL_SHARE

    @classmethod
    def from_budget(cls, budget: dict | None,
                    share: float | None = EVAL_SHARE) -> "Allowance":
        budget = budget or {}
        if share is None:
            return cls(None, None, None, share=None)
        runs = budget.get("max_runs_per_day")
        minutes = budget.get("max_minutes_per_day")
        credits = budget.get("max_credits_per_day")
        return cls(int(runs * share) if runs else None,
                   float(minutes) * share if minutes else None,
                   float(credits) * share if credits else None,
                   share=share)

    @property
    def configured(self) -> bool:
        return (self.runs is not None or self.minutes is not None
                or self.credits is not None)


#: evals.jsonl is append-only, one JSON record per line written by append().
#: A truncated final line (a kill mid-write) or a stray edit is noise to
#: skip - but more than this many malformed lines is a corrupt ledger, not a
#: noisy one, and the allowance math these readers feed (the 10% eval share,
#: the claude weekly cap, resume) must fail loudly rather than under-count
#: spend on a partial read.
LEDGER_MALFORMED_MAX = 5


def read_ledger(path) -> list:
    """The parsed lines of an evals.jsonl-shaped ledger - one json.loads value
    per line, dict or not (each caller's own shape check decides what counts
    as a record). Tolerates up to LEDGER_MALFORMED_MAX unparseable lines; past
    that the file is corrupt and this raises RunError. A missing file reads
    as []."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out, bad = [], 0
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            bad += 1
            if bad > LEDGER_MALFORMED_MAX:
                raise RunError(
                    f"{Path(path).name} has {bad} malformed line(s) - the eval "
                    "ledger is corrupt; fix or remove it before trusting its counts")
    return out


def used_today(evals_file: Path, today: str | None = None, catalog=None
               ) -> tuple[int, float, float]:
    """(paid Devin trials, their minutes, their credits) recorded today - the
    allowance's spent part. A trial on a model the catalog marks free
    (devin:swe-2-*) never consumed the allowance, so it is skipped; a record
    the catalog cannot place counts as paid - unknown fails closed, like
    model_sweep's stage-B ceiling."""
    today = today or datetime.now().astimezone().date().isoformat()
    runs, minutes, credits = 0, 0.0, 0.0
    for rec in read_ledger(evals_file):
        # `under` is the real config a template:<name> trial ran (its pin's
        # gated_under); a template trial gated under devin spends the same
        # Devin allowance a devin:* trial does.
        cfg_name = str(rec.get("under") or rec.get("config") or "")
        if not (isinstance(rec, dict) and cfg_name.startswith("devin")
                and str(rec.get("ts", ""))[:10] == today):
            continue
        try:
            exempt = not paid_devin(Config.parse(cfg_name), catalog)
        except RunError:
            exempt = False                  # an unparseable config is not proven free
        if exempt:
            continue
        runs += 1
        minutes += float(rec.get("minutes") or 0)
        credits += float(rec.get("credits") or 0)
    return runs, minutes, credits


CLAUDE_EVAL_WEEKLY_DEFAULT = 20    # trials/week; small on purpose - Robert 2026-09-27


def claude_weekly_cap(settings) -> int:
    """[budget] claude_eval_weekly_max, or CLAUDE_EVAL_WEEKLY_DEFAULT when the key is
    absent or unreadable. An explicit 0 is a real value, not "unset" - it disables
    claude eval configs entirely (`used >= 0` stops before the first trial)."""
    budget = dict(getattr(settings, "budget", None) or {})
    value = budget.get("claude_eval_weekly_max")
    if value is None:
        return CLAUDE_EVAL_WEEKLY_DEFAULT
    try:
        return int(value)
    except (TypeError, ValueError):
        return CLAUDE_EVAL_WEEKLY_DEFAULT


def used_this_week(evals_file: Path, config_prefix: str, now=None) -> int:
    """Trials recorded in the last 7 days whose config starts with `config_prefix`
    ("claude") - the same resume-safe counting `used_today` already does for Devin,
    widened to a rolling week and a config prefix instead of an exact date match."""
    from datetime import timedelta
    now = now or datetime.now().astimezone()
    cutoff = now - timedelta(days=7)
    count = 0
    for rec in read_ledger(evals_file):
        if not (isinstance(rec, dict)
                and str(rec.get("under") or rec.get("config") or "").startswith(config_prefix)):
            continue
        try:
            ts = datetime.fromisoformat(str(rec.get("ts")))
        except (TypeError, ValueError):
            continue
        if ts.tzinfo is None:
            ts = ts.astimezone()
        if ts >= cutoff:
            count += 1
    return count


def recorded(evals_file: Path, config: str, pin: str | None = None) -> dict[str, int]:
    """Trials already in evals.jsonl per task for `config`. For a template
    config the caller passes the resolved pin's digest, and only trials
    recorded under THAT pin count toward k - a re-pinned baseline or a
    re-registered candidate is a different measurement, never resumed
    against the trials the old pin produced."""
    out: dict[str, int] = {}
    for rec in read_ledger(evals_file):
        if not (isinstance(rec, dict) and rec.get("config") == config and rec.get("task")):
            continue
        if pin is not None and rec.get("pin") != pin:
            continue
        out[rec["task"]] = out.get(rec["task"], 0) + 1
    return out


def run(tasks: list[dict], cfg: Config, *, k: int, max_credits: float | None, repos: dict,
        out_dir: Path, seams: Seams | None = None, timeout_minutes: float = DEFAULT_TIMEOUT_MINUTES,
        keep: bool = False, say=print, allowance: Allowance | None = None,
        today: str | None = None, state_dir=None) -> list[Trial]:
    """k trials of `cfg` per task, in task order. A PAID Devin configuration stops before any
    trial that would pass today's eval allowance ([eval] share of the Devin daily runs,
    minutes and - when max_credits_per_day is configured - credits; 10% by default, 1.0
    or "none" uncapped) or `max_credits`; each trial's wall clock is capped at the
    minutes the allowance has left. A config whose model the catalog marks free
    (swe-2-*) is exempt: it never consumes the allowance and needs no ceiling.
    `repos` maps a task's repo name to its source checkout. A `template:<name>`
    config runs its registered candidate's pinned files under the candidate's
    gated_under config (template_candidates); `state_dir` is where the pins live
    (default: the folder the evals out_dir sits in)."""
    seams = seams or Seams()
    resolved = _template_resolved(cfg, Path(state_dir) if state_dir
                                  else Path(out_dir).parent)
    if resolved and not resolved.gated_under:
        raise RunError(f"template:{resolved.name} has no model binding "
                       "(gated_under) - register it with --under <agent:model> "
                       "first (`eval template register`)")
    launch_cfg = Config.parse(resolved.gated_under) if resolved else cfg
    devin = launch_cfg.agent.startswith("devin")
    claude_cfg = launch_cfg.agent.startswith("claude")
    if resolved:
        # The candidate launches under its own binding, so its lane and
        # free-lane rules are the real config's, checked before any checkout.
        refused = check_claude_eval_lane(launch_cfg)
        if launch_cfg.agent in runner.FREE_AGENTS:
            refused = refused or check_free_model(
                _settings(), _aider_model(launch_cfg, _settings()))
        if refused:
            raise RunError(refused)
    allowance = allowance or Allowance(None, None)
    catalog = seams.catalog() if devin else None
    paid = paid_devin(launch_cfg, catalog) if devin else False
    if (devin and paid and allowance.share is not None and not allowance.configured
            and max_credits is None):
        raise RunError("no Devin daily ceiling is configured ([budget] max_runs_per_day / "
                       "max_minutes_per_day / max_credits_per_day) to take the "
                       f"{allowance.share:.0%} eval share of: pass --max-credits")
    missing = sorted({t["repo"] for t in tasks} - set(repos))
    if missing:
        raise RunError(f"no checkout for {', '.join(missing)} under the workspace")
    runs_used, minutes_used, credits_used = \
        used_today(Path(out_dir) / EVALS_FILE, today, catalog) if devin else (0, 0.0, 0.0)
    claude_used = used_this_week(Path(out_dir) / EVALS_FILE, "claude") if claude_cfg else 0
    claude_cap = claude_weekly_cap(_settings()) if claude_cfg else None
    done = recorded(Path(out_dir) / EVALS_FILE, str(cfg),
                    pin=resolved.pin if resolved else None)
    spent, out = 0.0, []
    for task in tasks:
        # Resume: trials already recorded for this task and config count toward k, so a
        # batch the daily allowance stopped picks up where it left off the next day.
        for n in range(done.get(task["id"], 0) + 1, k + 1):
            limit = timeout_minutes
            if devin:
                if max_credits is not None and spent >= max_credits:
                    say(f"stopped: {spent:.2f} credits spent, the ceiling is {max_credits:g}")
                    return out
                if paid:
                    if allowance.runs is not None and runs_used >= allowance.runs:
                        say(f"stopped: {runs_used} Devin eval run(s) today, the eval share "
                            f"is {allowance.runs} ({allowance.share:.0%} of "
                            "max_runs_per_day)")
                        return out
                    if allowance.credits is not None and credits_used >= allowance.credits:
                        say(f"stopped: {credits_used:g} Devin eval credits today, the eval "
                            f"share is {allowance.credits:g} ({allowance.share:.0%} of "
                            "max_credits_per_day)")
                        return out
                    if allowance.minutes is not None:
                        left = allowance.minutes - minutes_used
                        if left <= 0:
                            say(f"stopped: {minutes_used:g} Devin eval minutes today, the "
                                f"eval share is {allowance.minutes:g} "
                                f"({allowance.share:.0%} of max_minutes_per_day)")
                            return out
                        limit = min(limit, left)
            if claude_cfg and claude_used >= claude_cap:
                say(f"stopped: {claude_used} claude eval trial(s) this week, the cap is "
                    f"{claude_cap} ([budget] claude_eval_weekly_max)")
                return out
            trial = run_trial(task, cfg, n, repos[task["repo"]], out_dir, seams=seams,
                              timeout_minutes=limit, keep=keep, template=resolved)
            spent += trial.credits
            runs_used = runs_used + 1
            minutes_used += trial.minutes
            credits_used += trial.credits
            claude_used += 1 if claude_cfg else 0
            append(Path(out_dir) / EVALS_FILE, trial)
            out.append(trial)
            say(f"{task['id']} #{n} {cfg}: {'RESOLVED' if trial.resolved else 'not resolved'} "
                f"f2p {trial.f2p[0]}/{trial.f2p[1]} p2p {trial.p2p[0]}/{trial.p2p[1]} "
                f"{trial.minutes:g} min {trial.credits:g} cr"
                + (f" ({trial.note})" if trial.note else ""))
    return out


SUITES_DIR = "suites"          # docs/evals/suites/<name>.txt: task ids in run order


def suite_ids(tasks_dir: Path, name: str) -> list[str] | None:
    """The ids a named suite file lists (blank lines and # comments skipped), in order; None
    when no such file - then `suite` filters on task.toml's suite field instead."""
    path = Path(tasks_dir).parent / SUITES_DIR / f"{name}.txt"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return [ln.split("#", 1)[0].strip() for ln in text.splitlines()
            if ln.split("#", 1)[0].strip()]


def select(tasks_dir: Path, ids=(), suite: str | None = None,
           include_contract_gaps: bool = False, say=print) -> list[dict]:
    listed = suite_ids(tasks_dir, suite) if suite else None
    if listed is not None:
        ids, suite = listed, None
    found = {}
    for d in sorted(Path(tasks_dir).glob("*/task.toml")):
        t = eval_tasks.load(d.parent)
        t["_dir"] = str(d.parent)
        if ids and t["id"] not in ids:
            continue
        if suite and t.get("suite") != suite:
            continue
        found[t["id"]] = t
    if ids and len(found) != len(set(ids)):
        raise RunError(f"unknown task id(s): {sorted(set(ids) - set(found))}")
    ordered = [found[i] for i in dict.fromkeys(ids)] if ids else list(found.values())
    out = []
    for t in ordered:
        # Contract gating: a task whose hidden tests pin an interface the directive
        # never specified measures grading brittleness, not capability. The check
        # annotates unrated tasks once (task.toml `contract`); `gap` tasks skip
        # unless --include-contract-gaps, `gap-filled` run normally.
        status = t.get("contract") or eval_tasks.annotate(t["_dir"])
        t["contract"] = status
        if status == "gap" and not include_contract_gaps:
            say(f"{t['id']}: skipped - contract gap (the hidden tests pin an interface "
                "the directive never specified; `eval harvest --recheck --fill-contracts` "
                "fills it, --include-contract-gaps runs it anyway)")
            continue
        out.append(t)
    return out


def _settings():
    try:
        from agentflow_loop import config
        return config.load()
    except Exception:                                                    # noqa: BLE001
        return None


def _ceilings(settings) -> dict:
    """The Devin ceilings the harness actually enforces (spend.cfg: the defaults when
    [budget] omits them, tightened by the power mode and observed capacity) - not the raw
    [budget] table, which is empty on an install that relies on the defaults."""
    if settings is None:
        return {}
    try:
        from agentflow_loop import spend
        return spend.cfg(settings)["devin_ceilings"]
    except Exception:                                                    # noqa: BLE001
        return dict(getattr(settings, "budget", None) or {})


def _state_dir() -> Path:
    s = _settings()
    return Path(s.state_dir) if s is not None else Path.home() / ".agentflow"


def main(args) -> int:
    from agentflow_loop import scorecard
    from agentflow_loop.config import REPO_ROOT
    from directive_queue_mcp import config as qconfig
    tasks_dir = Path(args.tasks) if args.tasks else Path(REPO_ROOT) / eval_tasks.TASKS_DIR
    try:
        cfg = Config.parse(args.config)
        s = _settings()
        if cfg.agent == "aider":
            # The free-lane gate ahead of any checkout or trial: a paid model
            # refuses here with zero trials run, not after k trials of billing
            # errors (2026-09-29: gemini/gemini-pro-latest ran anyway).
            refused = check_free_model(s, _aider_model(cfg, s))
            if refused:
                raise RunError(refused)
        refused = check_claude_eval_lane(cfg)
        if refused:
            raise RunError(refused)
        tasks = select(tasks_dir, args.task or (), args.suite,
                       include_contract_gaps=getattr(args, "include_contract_gaps", False))
        if not tasks:
            raise RunError("no tasks selected")
        root = scorecard.workspace(args.workspace)
        repos = {t["repo"]: root / t["repo"] for t in tasks if t["repo"] and (root / t["repo"]).is_dir()}
        # A task harvested with `--repo .` recorded an empty repo name (Path(".").name); that
        # task is this harness's own, so it checks out from this checkout, never from the
        # workspace root (2026-09-24: the first laptop baseline tried to fetch from C:/Github).
        repos.setdefault("", Path(REPO_ROOT))
        protected = sorted({t["repo"] for t in tasks} & set(qconfig.PROTECTED_REPOS))
        if protected:
            raise RunError(f"protected repo(s) {protected}: never run")
        out_dir = Path(args.out) if args.out else _state_dir() / "evals"
        run(tasks, cfg, k=args.k, max_credits=args.max_credits,
            repos=repos, out_dir=out_dir, timeout_minutes=args.timeout, keep=args.keep,
            allowance=Allowance.from_budget(_ceilings(s), share=eval_share(s)),
            state_dir=_state_dir())
    except RunError as exc:
        print(f"eval run refused: {exc}")
        return 1
    return 0
