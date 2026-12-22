"""
Launches Claude Code, Devin, or OpenClaw (Tobor) on an approved directive.

Fire-and-forget like ADR-002's dispatcher: the process is detached and
logs to dispatch_logs/. The agent reports back through the queue's own
set_directive_status tool. Claude runs get a per-run MCP config with
DQ_ACTOR=claude-dispatched so they can never approve or mark Done even
though Robert's interactive Claude Code uses the same server.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable
from ctypes import wintypes
from datetime import datetime, timedelta
from pathlib import Path

from directive_queue_mcp import (config, exitwatch, granted, prompt_contract,
                                 rule_refresh, sandbox, setup_causes, shell_rules,
                                 venv_pool)
from directive_queue_mcp.venv_console import restore_venv_console

log = logging.getLogger(__name__)

# Host-scoped claude assignees run the same claude CLI on the install they name;
# the suffix is queue routing, not a different binary. service.approve() refuses a
# host-scoped name on the wrong install before _dispatch ever runs.
CLAUDE_AGENTS = ("claude", "claude-tower", "claude-laptop", "claude-review-any")
# Same for the host-scoped devin names: one devin CLI per install; the suffix
# picks which install may run it (service checks HOST_SCOPED fail-closed).
# devin-any is the capability-pool alias (pipeline-v2 D2): identical CLI and
# admission path, claimed by whichever install wins the CAS.
DEVIN_AGENTS = ("devin", "devin-tower", "devin-laptop", "devin-any")
# The free lane: an `aider`-assigned directive dispatches `agentflow free-run`
# (the wrapper that drives Aider over the install's [free] code_models), not a
# model CLI directly. The -tower/-laptop suffixes are host-scoped exactly like
# the devin variants; free-any is the same lane under a pool name - an alias,
# no free-lane authority aider doesn't already have.
FREE_AGENTS = ("aider", "aider-laptop", "aider-tower", "free-any")
# The Antigravity lane: an `antigravity`-assigned directive dispatches
# `agentflow antigravity-run` (the wrapper that drives `agy` in print mode and grades its
# own output), never the `agy` binary directly - see antigravity_run.py's module docstring
# for why (agy's headless denials are soft: exit 0, a `denied_actions` array, no callback
# to the queue - unlike Devin/Claude, which call our MCP tools themselves mid-session).
ANTIGRAVITY_AGENTS = ("antigravity", "tower-d", "antigravity-laptop", "antigravity-cleanroom")
# The opencode lane is never an assignee: a drain routes an eligible row there
# (agentflow_loop.opencode_lane) and _dispatch launches it under this name.
OPENCODE_AGENTS = ("opencode",)
AGENTS = CLAUDE_AGENTS + DEVIN_AGENTS + ("tobor",) + FREE_AGENTS + ANTIGRAVITY_AGENTS
CODE_AGENTS = CLAUDE_AGENTS + DEVIN_AGENTS + FREE_AGENTS + ANTIGRAVITY_AGENTS + OPENCODE_AGENTS

#: 2026-09-26 (Tower devin-overseer sessions.db review): refusals were not limited to a
#: regex "|" inside a search pattern. Real dead calls: `Get-ChildItem "<wt>\docs\notes" |
#: Select-Object Name` (inside the worktree, killed on the pipe alone); `cd <wt> && grep -n
#: "textual" pyproject.toml ... ; uv run python -c "..." 2>&1 | tail -3`; `cd <wt> && grep
#: ... && sed -n "25,37p" levels.py && sed -n "95,120p" levels.py`. Any chain with |, &&, ;
#: or a redirect whose segments are not ALL individually allow-listed drops to a
#: confirmation prompt a headless run cannot answer, and a leading `cd` is always pointless
#: - the working directory is already the worktree. Stated first, on its own, and in plain
#: terms because NO_SERVERS_RULE's own compound-command sentence was already in the prompt
#: and still got missed live.
ONE_COMMAND_RULE = (
    "One command per shell call, always: no |, no &&, no ;, no redirects (2>, >, >>), and "
    "no cd prefix - the working directory is already the worktree, so `cd <path> && "
    "<command>` is two commands chained together and the whole chain is refused. Use the "
    "built-in Read, Grep and Glob tools to read and search files instead of a shell command; "
    "never run python -c or any other interpreter one-liner. If a task needs several steps, "
    "run them as separate calls, one at a time."
)

NO_SERVERS_RULE = (
    "Do not start servers, background processes or interactive smoke tests; verify with the test suite instead. "
    "Run shell commands one at a time: no pipes (|), no redirects (2>$null, >file), no && or ; chains, no $(...), no heredocs, no cat; stage files with git add "
    "and commit with a plain single-line git commit -m \"<one line>\" (headless runs refuse compound commands). "
    "If a command is refused, stop and call set_directive_status with status='Blocked' and the refused command in note "
    "- never retry it with a different flag or form (git checkout --, git checkout -b/git switch -c, git push --force, "
    "git reset --hard, git rm, git merge/rebase/stash are refused on purpose, not by accident; a variant of the same "
    "operation is refused too). On a detached HEAD, `git checkout -b <name>`/`git switch -c <name>` are refused like "
    "every other checkout/switch form - make a work branch with `git branch <name>` instead (it does not move HEAD) "
    "and keep working on the same detached commit; committing directly on the detached HEAD with no branch at all "
    "is fine too."
)

#: Refusals are terminal in practice, so this rule is about not earning one. NO_SERVERS_RULE
#: asks a refused agent to report Blocked, but a headless CLI ends the run at the rejection
#: and never hands control back — 7 of the 14 dispatches up to 2026-09-20 stopped exactly
#: there. Each had run the repo's tests with the PATH python rather than its own runner
#: (RFDGameStudio is a uv workspace, so bare pytest cannot import itch_publisher), read the
#: collection error as a broken environment, and reached for an install command.
# 2026-09-24 (laptop): three Devin runs died on "rejected a tool call that requires
# confirmation" during discovery probes, not during the work - a headless run cannot answer
# the confirmation, so an unlisted probe ends it silently.
#: 2026-09-26 (7-day evidence review, 452 headless-dispatch refusals): compound commands were
#: 22% of them, and the top single shape by far (36/wk) was a read-only PowerShell call piped
#: to Select-Object to narrow its columns - `Get-Process -Id 1234 | Select-Object Id,ProcessName`
#: reads as compound and dies, same as `git log --oneline -30 | Select-Object -First 5` piping to
#: narrow row count. Both have a pipe-free equivalent, so the bad/good pair leads the rule instead
#: of trailing after a paragraph of other guidance - the existing compound-command sentence below
#: was already in the prompt and still got missed live (see NO_SERVERS_RULE's own history).

ENVIRONMENT_FACTS = (
    "The environment is ready: the repo's Python (3.12, via uv) and every dependency in its lock file "
    "are already installed in this worktree. The dispatcher created this worktree and ran the "
    "dependency install itself - setup commands (`git worktree`, `uv sync`, `npm install`, "
    "`pip install`) are already done; repeating one is refused, and the run ends. "
    "Don't check versions or installed packages (no `pip show`, "
    "`pip list`, `python -c`, or `import x; print(x.__version__)`). They are refused, and the run ends. "
    "If you truly need to confirm the toolchain, the ONE allowed check is `uv run python --version`. "
    "Otherwise start the directive's work. "
    "Edit files ONLY with the file-editing tool. Never edit through the shell: no "
    "`sed -i`, `awk -i`, `perl -i`, and no `>`/`>>` redirection into a source file - "
    "each of those is refused and the run ends. "
    "Never probe processes or machine state outside the worktree: no `Get-Process`, "
    "`tasklist`, `ps`, `taskkill`, `Stop-Process`, `netstat`, or `Get-Service`. If the "
    "work seems to need to know whether something is running, stop and write that in "
    "the Status row instead - a headless run cannot answer the confirmation those "
    "trigger."
)

PROBE_RULE = (
    "READ FIRST - the #1 cause of a dead run is a shell command with a pipe, &&, ;, or "
    "( )/quotes hiding one of those: the compound-command detector refuses it and a headless "
    "run cannot answer the confirmation. "
    "Bad: `Get-Content <path> | Select-Object -First 20`. "
    "Good: `Get-Content <path> -TotalCount 20` - read the first 20 lines with the "
    "command's own flag; if you only need to know the file's top, the flag already "
    "answers that, no pipe needed. "
    "Bad: `git log --oneline -30 | Select-Object -First 5` (or `| head -5`). "
    "Good: `git log --oneline -5` - use git's own -N flag instead of piping to narrow it. "
    "Look around only with read-only commands the permissions allow: read a file with "
    "Get-Content <path> (or type <path>), list with Get-ChildItem or dir, search with "
    "Select-String or findstr, and use git status / log / show / diff / ls-files with no flag "
    "before the subcommand (never git -C or git --no-pager). To inspect a DIFFERENT repo or "
    "worktree than your own (never your own - you are already there), run `cd <path>` as its "
    "own call, then the git/read commands as separate calls after - the working directory "
    "carries over between calls. That is not the same as the refused `cd <path> && ...` or "
    "`git -C <path> ...` forms. Never probe with an interpreter "
    "one-liner (node -e, python -c, npx <script>) or a module invocation standing in for the "
    "declared test/build command (python -m some.module, or a venv's own python.exe path): it "
    "needs a confirmation a headless run cannot "
    "give, and the run dies without a report. "
    "Prefer the built-in Grep/Read tools for searching; in shell commands, never put |, ( or ) "
    "inside a pattern argument (a regex alternation like foo|bar reads as a pipe to the "
    "compound-command detector and gets refused) - run separate searches instead."
)

TEST_RUNNER_RULE = (
    "Run the repo's tests with the repo's OWN runner, which is what the permission rules allow: "
    "a uv workspace needs `uv run pytest`, not bare pytest or python -m pytest. "
    "A collection or import error from the wrong runner is not a broken environment. "
    "Never install packages or otherwise change the environment — those commands are refused, "
    "and a refusal ends your run before you can report it. "
    "Invoke the repo's own tools through their declared wrapper form only (`uv run agentflow "
    "<cmd>`, `npx vitest run`) - never a direct venv interpreter path (.venv/Scripts/python.exe) "
    "or a node_modules/.bin/<tool> relative path standing in for it: the permission rules grant "
    "the wrapper form, not the binary it resolves to, and the direct path is refused even when "
    "the wrapped tool is allowed. "
    "A run's fail-fix-recheck loop may rerun only the failures with `uv run pytest -q -rfEs "
    "--lf` (or `--nf`) - `--lf` is the inner loop, never a substitute for the reported "
    "full-suite tail a Verification section asks for."
)

#: Documented so a run whose directive carries a `## Sub-tasks` checklist knows the
#: spawn verb exists (sub-tasks spec S7): expansion happens inside the parent's own
#: run — one create_directive call per line — never a tick-side scan in this phase.
SUBTASKS_RULE = (
    "If the directive has a `## Sub-tasks` section, each "
    "`- [ ] title | kind | assignee | one-line scope` line declares a child directive to spawn "
    "inside this run: call the directive-queue tool create_directive once per line with "
    "parent=<this directive's filename>, filename=<a short slug>, status='Queued', and title, "
    "body and assigned_to taken from the line. A refusal (depth/children caps, a parent that is "
    "not live) means do that line's work yourself inside this run and say so in the report. "
    "After a successful spawn rewrite the line to `- [x] title → <child file>` in the directive."
)

#: 2026-09-25 (Tower): ExampleMCP JobQueue died on `rm` of a throwaway probe
#: file it had just created - a deletion is refused by the sandbox, and the
#: refusal is terminal. Stating the constraint up front is cheaper than a
#: dead run.
SCRATCH_RULE = (
    "Never create a file you would need to delete; scratch goes under .devin-scratch/ and stays."
)

#: 2026-09-25 (Tower): WhisperUI 001 died on a web fetch plus `gh release
#: list` - one call in a batch of parallel tool calls was refused, and the
#: refusal cancelled the others with it. NO_SERVERS_RULE already forbids
#: compound shell commands (&&, ;) for a different reason; this is about
#: parallel TOOL calls in the same turn.
SERIAL_ON_RISK_RULE = (
    "Run one command per call when any of them might be refused; a refusal cancels the "
    "parallel calls with it."
)


class RunnerError(Exception):
    """The agent could not be launched; nothing was started."""


#: The checkout this code belongs to (packages/queue/directive_queue_mcp/runner.py
#: -> the repo root). resolve_cli's uv fallback runs the wrapper's project through it.
_HARNESS_ROOT = Path(__file__).resolve().parents[3]


def resolve_cli(agent: str) -> str:
    if agent in DEVIN_AGENTS:
        devin_cli = config.devin_cli_path()
        if devin_cli is None:
            raise RunnerError("devin CLI not found — set DEVIN_CLI_PATH, or [cli] devin in agentflow.toml, or put devin on PATH")
        if Path(devin_cli).exists():
            return str(devin_cli)
        raise RunnerError(f"devin CLI not found at {devin_cli} — set DEVIN_CLI_PATH, or [cli] devin in agentflow.toml, or put devin on PATH")
    if agent in ANTIGRAVITY_AGENTS + OPENCODE_AGENTS:
        # An antigravity run launches `agentflow antigravity-run`, the wrapper that
        # drives `agy` - never the agy binary itself, which the wrapper resolves at
        # run time so a missing binary reports Blocked through the queue instead of
        # failing the whole dispatch at launch. Same interpreter-first shape as the
        # free lane's resolve below.
        try:
            import agentflow_loop.cli  # noqa: F401
            return sys.executable
        except ImportError:
            if shutil.which("uv"):
                return "uv"
            raise RunnerError(
                f"cannot launch an {agent} run: agentflow_loop is not importable from "
                f"{sys.executable} and uv is not on PATH")
    if agent in FREE_AGENTS:
        # A free run launches `agentflow free-run`, the wrapper that drives Aider —
        # not aider itself. Prefer the interpreter this queue runs under when it can
        # import agentflow_loop (the AgentFlow venv's); "uv" is the fallback and
        # build_command points it at this checkout's project.
        try:
            import agentflow_loop.cli  # noqa: F401
            return sys.executable
        except ImportError:
            if shutil.which("uv"):
                return "uv"
            raise RunnerError(
                "cannot launch a free run: agentflow_loop is not importable from "
                f"{sys.executable} and uv is not on PATH")
    name = config.claude_cli() if agent in CLAUDE_AGENTS else {"tobor": config.OPENCLAW_CLI}.get(agent)
    if name is None:
        raise RunnerError(f"unknown agent {agent!r}; use one of {AGENTS}")
    found = shutil.which(name)
    if not found:
        label = "claude" if agent in CLAUDE_AGENTS else "openclaw"
        raise RunnerError(f"{label} CLI not found on PATH (looked for {name!r})")
    return found


def build_prompt(directive_path: Path, repo: str, filename: str, branch: str | None, workdir: Path,
                 agent: str | None = None, extra_allow: Iterable[str] = (),
                 repo_root: Path | None = None, depends_on: tuple[str, ...] = (),
                 focus_pack: str = "", lessons: str = "", lane: str | None = None,
                 variants_dir=None, variant_notes: list | None = None) -> str:
    parts = [
        f"You are working on the directive at {directive_path} (repo {repo}).",
        "Read it in full and follow it exactly; its scope, rules and completion criteria are not suggestions.",
    ]
    if depends_on:
        parts.append(
            "This directive's prerequisites (" + ", ".join(depends_on) + ") are already "
            "confirmed merged as of dispatch — do not re-verify them with git merge-base, "
            "git log, git diff, or any other command; proceed as if they are in your worktree."
        )
    if branch:
        parts += [
            f"Work only in {workdir}, which is a git worktree on branch {branch}.",
            f"Commit your work to {branch} with clear messages; never merge, rebase onto, or push to the default branch.",
            ONE_COMMAND_RULE,
            NO_SERVERS_RULE,
            ENVIRONMENT_FACTS,
            PROBE_RULE,
            TEST_RUNNER_RULE,
            SUBTASKS_RULE,
            SCRATCH_RULE,
            SERIAL_ON_RISK_RULE,
            shell_rules.shell_rules_block(),
        ]
        if agent in DEVIN_AGENTS:
            # Devin runs get a literal push grant for this branch in their
            # per-run config (see write_devin_config) - telling them is what
            # makes the work actually leave the worktree. Which publish path
            # the prompt names is the same decision _push_grant makes: when
            # this install's canonical remote is not its local origin, a plain
            # push would land on the mirror, so the run is pointed at the
            # audited publish tool instead (or told it cannot publish at all).
            canon = config.canonical_remote_name(repo_root or workdir, repo)
            if canon is None or canon == "origin":
                parts.append(
                    f"When the work is committed, publish it with git push -u origin {branch} "
                    "- your own branch is the only push your permissions allow; every other push is refused."
                )
            elif config.publish_url():
                parts.append(
                    f"When the work is committed, publish it with uv run agentflow publish branch {branch} "
                    "- this install's canonical remote is not its local origin, so a plain git push "
                    "would land on the mirror, not the copy of record; your own branch is the only one "
                    "this grants."
                )
            else:
                parts.append(
                    f"This install's canonical remote ({config.canonical_account(repo)}) is not "
                    "configured under [publish]; publishing this branch is not possible from here. "
                    "Stop and report — do not fall back to git push origin."
                )
            parts.append(granted.granted_surface(list(config.load_devin_rules()[0]), list(extra_allow)))
    if agent in OPENCODE_AGENTS:
        parts += [
            f"Commit your work on {branch} locally with clear messages. Never push, and never "
            "touch remotes, git config or the network - those are refused. When you exit, the "
            "harness publishes the branch and writes the queue status (Review when the branch "
            "carries commits, Blocked otherwise).",
            "This run has no directive-queue tools: wherever this prompt says to call "
            "set_directive_status or create_directive, do that work yourself and say why in "
            "one line as the last line of your output instead.",
            "If you cannot finish, say why in one line as the last line of your output.",
            "Only Robert marks work Done.",
        ]
    else:
        parts += [
            f"When finished, call the directive-queue tool set_directive_status(repo={repo!r}, filename={filename!r}, "
            f"status='Review', expected_status='In progress'"
            + (f", branch={branch!r}" if branch else "")
            + ").",
            "If you cannot finish, call set_directive_status with status='Blocked', expected_status='In progress', "
            "and a one-line reason in note.",
            "Only Robert marks work Done.",
        ]
    # The hyper-focus repo pack (agentflow_loop.focus_pack, computed at the
    # _dispatch call site) is appended after every existing entry - the same
    # additive-only rule the lessons/depends_on parameters follow.
    if focus_pack:
        parts.append(f"Context on this repo:\n{focus_pack}")
    # Silver-row lessons (agentflow_loop.lessons, computed at the _dispatch call
    # site) ride at the very end - appended, like depends_on and focus_pack,
    # never interleaved into the existing entries.
    if lessons:
        parts.append(f"Lessons from past attempts on similar work:\n{lessons}")
    # The contract seam (docs/prompts/CONTRACT.md): the rules body above is the
    # Variant part, swapped for the lane's file when variants/<lane>.md exists.
    # With no variant file - or only the default, which is this text verbatim -
    # assemble returns the prompt unchanged. A broken variant never escapes
    # into _dispatch: the run falls back to the default body (and to the
    # untouched text if even that fails) and says so - on this log, and to the
    # caller through `variant_notes` so _dispatch can record it on the queue's
    # own log line.
    text = " ".join(parts)
    try:
        return prompt_contract.assemble(text, lane=lane,
                                        variants_dir=variants_dir)
    except (prompt_contract.PromptContractError, UnicodeDecodeError,
            OSError) as exc:
        note = f"variant {lane or 'default'} unusable: {exc}, default used"
        log.warning("%s", note)
        if variant_notes is not None:
            variant_notes.append(note)
        try:
            return prompt_contract.assemble(text, lane=None,
                                            variants_dir=variants_dir)
        except (prompt_contract.PromptContractError, UnicodeDecodeError,
                OSError):
            return text


def write_mcp_config(path: Path, actor: str, extra_env: dict | None = None) -> Path:
    """The dispatched Claude run's MCP config: the queue server as `actor`, plus `extra_env`
    (the mailbox hub/token/name, so the run's mailbox tools work by default)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "mcpServers": {
            "directive-queue": {
                "command": sys.executable,
                "args": ["-m", "directive_queue_mcp.server"],
                "env": {"DQ_ACTOR": actor, "WORKSPACE_ROOT": str(config.WORKSPACE_ROOT),
                        **(extra_env or {})},
            }
        }
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


#: Every byte that could continue a command after the granted literal. An allow
#: `Exec(git push origin directive/foo)` matches by PREFIX, so it also covers
#: `...directive/foo --force`, `...foo:main`, `...foo extra` and `...foobar`.
#: Deny always wins over allow, so one deny per continuation byte closes the
#: literal off again: only the exact granted command survives.
_PUSH_SUFFIX_BYTES = "".join(chr(c) for c in range(32, 127)) + "\t"


def _push_grant(repo_root: Path | None, repo: str | None, branch: str | None) -> tuple[list[str], list[str]]:
    """The (allow, deny) pair publishing this run's own branch, and nothing more.

    Deny wins over allow in this engine, which is why the grant is per-run and
    never global: a global `Exec(git push ...)` deny would prefix-match and kill
    it, while a global allow broad enough to work (`Exec(git push)`,
    `Exec(git push origin directive/)`) would also admit pushes - other
    branches, refspecs, force forms - that no deny could then exclude without
    killing the grant again. The branch name is known at dispatch time, so the
    literal grant is written into each run's own config instead (2026-09-22:
    three runs reported Review for work that never left their worktrees).
    Publishing a work branch is publication, not integration - only Robert
    merges.

    A branch that is not `directive/<slug>` gets no grant: the run then cannot
    push at all, which is the correct failure for a dispatch that lost its
    branch name.

    Which publish path the grant names depends on this install's canonical
    remote (config.canonical_remote_name): when it is `origin` or unset - the
    laptop's shape, and every repo with no canonical remote at all - the grant
    is the plain `git push [-u] origin <branch>` as always. When canonical is
    reached under another local name (the Tower: origin is the mirror) the
    grant is `uv run agentflow publish branch <branch>` - the audited ff-only
    path to the copy of record - and a plain `git push origin` is granted to
    nobody. When canonical exists but `[publish]` is not configured there is
    no push grant at all: a run that cannot reach canonical must say so, not
    quietly mirror its work.
    """
    if not branch or not re.fullmatch(r"directive/[a-z0-9][a-z0-9-]*", branch):
        return [], []
    canon = (config.canonical_remote_name(repo_root, repo)
             if repo_root is not None else None)
    if canon is None or canon == "origin":
        allow = [f"Exec(git push origin {branch})",
                 f"Exec(git push -u origin {branch})"]
        deny = [f"Exec({form} origin {branch}{c})"
                for form in ("git push", "git push -u")
                for c in _PUSH_SUFFIX_BYTES]
        return allow, deny
    if not config.publish_url():
        return [], []
    allow = [f"Exec(uv run agentflow publish branch {branch})"]
    deny = [f"Exec(uv run agentflow publish branch {branch}{c})"
            for c in _PUSH_SUFFIX_BYTES]
    return allow, deny


def write_devin_config(path: Path, worktree: Path | None = None,
                       extra_allow: Iterable[str] = (), branch: str | None = None,
                       repo_root: Path | None = None, repo: str | None = None,
                       extra_env: dict | None = None,
                       rules: tuple[tuple[str, ...], tuple[str, ...]] | None = None) -> Path:
    """A run config: the base config's non-permission keys, plus OUR rule set only.

    The base config's own permissions are NOT merged (2026-09-22). Robert's live base
    config accumulates whatever an interactive "always allow" click saved, and it was
    found carrying `Fetch(domain:*)`, a bare `Exec(python)`, a bare `Exec(git)` (which
    defeats every `Exec(git push)` deny by prefix) and an empty `Write()`. A dispatched
    run inherited all of it, while the worktree it actually needs to write had no grant
    at all - the SyncBusMCP roadmap run was refused reading files inside its own
    worktree. The devin adapter in packages/devin composes rules the same way and says
    the same thing; this brings the queue's own writer in line with it.

    extra_allow is the directive's declared `## Sandbox needs`, already vetted by
    sandbox.validate: a scoped grant written into this run's config only, never into
    devin_rules.json.

    `branch` is the dispatch's own directive/* branch: passing it injects the
    literal `git push [-u] origin <branch>` grant (plus the denies closing it off
    again - see _push_grant) so the run's commits can leave the worktree.

    The payload also carries the run's own `mcpServers.directive-queue` entry -
    the same per-run registration a Claude dispatch gets via --mcp-config
    (write_mcp_config), under the "devin-dispatched" actor, so a Devin run's
    queue access never depends on whatever the install's persistent
    mcp_config.json happens to contain. `extra_env` rides along exactly as it
    does for Claude (the mailbox hub/token/name).

    `rules`, when given, replaces the load_devin_rules() set entirely - a
    role-scoped allow/deny pair such as the read-only review roles'
    (config.READONLY_ALLOW_RULES + READONLY_EXTRA_DENY_RULES). With no
    worktree and no branch the config grants no Write() and no push at all.
    """
    base_path = Path(config.DEVIN_BASE_CONFIG)
    payload: dict = {}
    if base_path.exists():
        try:
            raw = json.loads(base_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise RunnerError(f"Devin base config {base_path} could not be read: {exc}") from exc
        if isinstance(raw, dict):
            payload = {key: value for key, value in raw.items() if key != "permissions"}
    allow_rules, deny_rules = rules if rules is not None else config.load_devin_rules()
    push_allow, push_deny = _push_grant(repo_root or worktree, repo, branch)
    allow: list[str] = []
    for rule in (*allow_rules, *push_allow, *extra_allow):
        if rule not in allow:
            allow.append(rule)
    if worktree is not None:
        allow.append(f"Write({worktree})")
        allow.append(f"Read({worktree})")
    # devin.exe writes long shell output to %TEMP%\devin.exe-overflows\... and then
    # reads it back itself - without a grant here that read is refused (seen live:
    # `sed -n 95,113p "C:\Users\...\Temp\devin.exe-overflows\shell-...\content.txt"`).
    # Resolved per call, like the rest of this function, not frozen at import time.
    # TEMP read straight from the environment is what %TEMP% expanded to on Windows;
    # off Windows expandvars never expands %VAR%, so the grant came out as the
    # relative path "%TEMP%/..." - a host without TEMP uses the platform temp dir.
    overflow_dir = Path(os.environ.get("TEMP") or tempfile.gettempdir()) / "devin.exe-overflows"
    allow.append(f"Read({overflow_dir})")
    payload["permissions"] = {"allow": allow, "deny": [*deny_rules, *push_deny]}
    servers = payload.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    servers["directive-queue"] = {
        "command": sys.executable,
        "args": ["-m", "directive_queue_mcp.server"],
        "env": {"DQ_ACTOR": "devin-dispatched", "WORKSPACE_ROOT": str(config.WORKSPACE_ROOT),
                **(extra_env or {})},
    }
    payload["mcpServers"] = servers
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def build_command(
    agent: str, cli: str, prompt: str, mcp_config: Path | None, devin_config: Path | None = None,
    model: str | None = None, repo: str | None = None, filename: str | None = None,
    permission_mode: str | None = None, prompt_file: Path | None = None,
    workdir: Path | None = None,
) -> list[str]:
    if agent in OPENCODE_AGENTS:
        # `agentflow opencode run <worktree> --prompt-file <file>`: opencode_agent's
        # own gates (allow-list, registry, smoke, usage, denies, timeout) run inside
        # it; --directive puts it in dispatched mode, so it reports the row's status.
        if not filename or prompt_file is None or workdir is None:
            raise RunnerError("an opencode run needs the directive filename, a prompt file "
                              "and the worktree")
        tail = ["opencode", "run", str(workdir), "--prompt-file", str(prompt_file)]
        if model:
            tail += ["--model", model]
        tail += ["--directive", filename]
        if cli == "uv":
            return [cli, "run", "--project", str(_HARNESS_ROOT), "agentflow", *tail]
        return [cli, "-m", "agentflow_loop.cli", *tail]
    if agent in CLAUDE_AGENTS:
        command = [cli, "-p", prompt, "--permission-mode", config.CLAUDE_PERMISSION_MODE]
        # Claude model lanes (Claude_Model_Lanes §3.1): service._launch_model
        # resolves the row/default to a claude slug; it is the only source, so a
        # dispatch either names a lane's slug or goes without the flag.
        if model:
            command += ["--model", model]
        if mcp_config is not None:
            command += ["--mcp-config", str(mcp_config), "--strict-mcp-config"]
        return command + ["--allowedTools", *config.CLAUDE_ALLOWED_TOOLS]
    if agent in DEVIN_AGENTS:
        # permission_mode is the dispatch policy's answer (permission_policy);
        # config.DEVIN_PERMISSION_MODE is the fallback a caller without a
        # policy answer gets - byte-identical to before the policy landed.
        command = [cli, "-p", prompt, "--permission-mode",
                   permission_mode or config.DEVIN_PERMISSION_MODE,
                   "--respect-workspace-trust", "false"]
        if devin_config is not None:
            command += ["--config", str(devin_config)]
        # The cheap lane's only difference at launch: `devin --model <slug>` - the
        # flag devin_cli_mcp's adapter verified against the installed CLI.
        if model:
            command += ["--model", model]
        return command
    if agent in ANTIGRAVITY_AGENTS:
        # Same wrapper contract as the free lane: the launched process is
        # `agentflow antigravity-run`, which reads the directive itself.
        if not repo or not filename:
            raise RunnerError("an antigravity run needs the repo and the directive filename")
        if cli == "uv":
            return [cli, "run", "--project", str(_HARNESS_ROOT), "agentflow", "antigravity-run",
                    repo, filename]
        return [cli, "-m", "agentflow_loop.cli", "antigravity-run", repo, filename]
    if agent in FREE_AGENTS:
        # The launched process is the wrapper, which reads the directive itself —
        # the prompt build above does not apply to it.
        if not repo or not filename:
            raise RunnerError("a free run needs the repo and the directive filename")
        if cli == "uv":
            # resolve_cli's fallback: agentflow_loop was not importable from this
            # interpreter, so run the wrapper through this checkout's uv project.
            return [cli, "run", "--project", str(_HARNESS_ROOT), "agentflow", "free-run",
                    repo, filename]
        return [cli, "-m", "agentflow_loop.cli", "free-run", repo, filename]
    if agent == "tobor":
        return [cli, "agent", "--agent", "main", "-m", prompt]
    raise RunnerError(f"unknown agent {agent!r}; use one of {AGENTS}")


#: Stripped from every dispatch. The virtualenv vars because a dispatched agent must
#: use the *target* repo's interpreter; the Anthropic keys because they must not
#: override Robert's Max login (see clean_env).
_DROP_FROM_DISPATCH = (
    "VIRTUAL_ENV", "PYTHONHOME", "PYTHONSTARTUP",
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
)


#: A dispatch's process tree must never open a browser. Aider's API-error path
#: (aider/coders/base_coder.py:946 check_and_open_urls -> io.offer_url ->
#: webbrowser.open, run under --yes-always so the offer answers itself) opened
#: the user's browser in a loop on 2026-09-29 over a billing error. With
#: BROWSER set, webbrowser.get() yields a GenericBrowser whose open() runs
#: Popen(<name> + [url]) - so the value must be a *command* that ignores its
#: argument and exits: "cmd /c exit 0" on Windows, "true" elsewhere. The open()
#: returns success having opened nothing. AIDER_DETECT_URLS=false is a second
#: net for the pasted-URL path only; it never reaches the API-error one.
#:
#: clean_env() exports this (Chrome_Watchdog_Browser_Leak, 2026-10-11): the
#: no-op used to be merged only in launch(), which left every other spawn that
#: reuses the dispatch env - free_run's aider child, the overseer's devin and
#: ACP children, the legacy dispatcher - inheriting whatever BROWSER the parent
#: happened to hold. Any spawn that still needs the marker gone removes it the
#: way overseer.py removes AGENTFLOW_DISPATCHED.
NO_BROWSER_ENV = {
    "BROWSER": "cmd /c exit 0" if os.name == "nt" else "true",
    "AIDER_DETECT_URLS": "false",
}


def clean_env() -> dict[str, str]:
    """The controller's environment minus its own virtualenv and any API-key auth source.

    Dispatches are often started from `uv run` inside this repo, which puts
    DirectiveQueueMCP's .venv on PATH and sets VIRTUAL_ENV. A dispatched agent that
    inherits it runs the *wrong* interpreter in the target repo — PhantomArbiter's
    paper harness dispatch (2026-09-19) died probing for a Python that had the test
    plugins its own repo needs, because `python` resolved to this repo's venv.

    ANTHROPIC_API_KEY is set at Windows User scope on this machine, so every dispatch
    inherits it. The CLI prefers an API key over Robert's Max login and that key's
    account has no credit, so a dispatched `claude -p` dies in about six seconds with
    "Credit balance is too low" — the failure that killed 11 of 12 Trinity heartbeat
    wakes on 2026-09-20 before it was traced. Devin dispatches are unaffected: its CLI
    carries its own auth.

    NO_BROWSER_ENV is merged in here too, not just at launch(): every child env built
    on this one (free_run's aider, the overseer's devin/ACP, a provisioning step)
    gets the browser no-op whether or not its own spawn site remembered it.
    """
    env = {k: v for k, v in os.environ.items() if k not in _DROP_FROM_DISPATCH}
    env.update(NO_BROWSER_ENV)
    # Marks the run as a dispatch; the queue server downgrades a delegate actor inside it.
    env["AGENTFLOW_DISPATCHED"] = "1"
    venv = os.environ.get("VIRTUAL_ENV")
    if env.get("PATH"):
        parts = env["PATH"].split(os.pathsep)
        keep = [p for p in parts if p and not _is_venv_path(p, venv)]
        env["PATH"] = os.pathsep.join(keep)
    return env


def _is_venv_path(entry: str, venv: str | None) -> bool:
    low = entry.replace("/", "\\").lower()
    if venv and low.startswith(venv.replace("/", "\\").lower()):
        return True
    return "\\.venv\\" in low or low.endswith("\\.venv") or "\\.venv\\scripts" in low


#: Seconds one provisioning step gets. A warm `uv sync` is seconds; a cold uv
#: cache on a fresh machine can take minutes - bounded either way.
PROVISION_TIMEOUT = 600
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

#: The env a spawned run reads to know the dispatcher already provisioned its
#: worktree (worktree created, shared deps linked, install commands run). The
#: prompt says the same thing in ENVIRONMENT_FACTS; the flag is the
#: machine-readable half, so a wrapper or watcher can check it without parsing
#: prompt text.
PREPROVISIONED_ENV = "AGENTFLOW_PREPROVISIONED"


def _provision_plan(repo_root: Path, workdir: Path) -> tuple[list[str], dict[str, int]]:
    """(setup commands, per-step timeouts) a dispatch worktree needs before spawn.

    The repo's recorded bootstrap wins when one exists - [verify.recipes.<repo>].setup,
    the same list verify._run_recipe runs as the check's "setup" stage. With none
    recorded the convention is `uv sync --frozen` for a uv-locked checkout: a uv
    project's .venv is deliberately NOT linked into the worktree (worktree.py's
    shared_dirs skips it - a junctioned venv's editable installs get repointed at
    the worktree and the main checkout is left broken), so the worktree builds its
    own from the lock and the uv cache. Nothing recorded and no lockfile means
    nothing to install.

    The returned plan is also venv_pool.share_venv's eligibility input: only the
    default ["uv sync --frozen"] plan can a dependency-only pool stand in for -
    a bespoke recipe always keeps the private path.
    """
    try:
        from agentflow_loop import verify as loop_verify
        recipe = loop_verify.recipe_for(repo_root)
    except Exception:                                                    # noqa: BLE001
        recipe = None
    if recipe is not None and recipe.setup:
        return list(recipe.setup), dict(recipe.timeouts or {})
    if (workdir / "uv.lock").is_file():
        return ["uv sync --frozen"], {}
    return [], {}


#: Setup-only environment overrides, merged on top of clean_env() for
#: provisioning steps. UV_LINK_MODE=copy makes uv copy cached package files
#: into a worktree .venv instead of hard-linking them: NTFS caps hard links
#: per file (~1023, Windows error 1142) and enough dispatch worktrees hit
#: that cap - the "failed to hardlink file from <other worktree>\.venv\...
#: to <uv cache>" death. A User-scope env var set after the queue server
#: started is invisible to it, so the code sets it itself.
SETUP_ENV_OVERRIDES = {"UV_LINK_MODE": "copy"}

#: Seconds a retried setup step waits before its second run; tests monkeypatch
#: it to 0. Bounded by design - one pause, one retry, never a backoff loop.
SETUP_RETRY_PAUSE = 2.0


def setup_env() -> dict[str, str]:
    """clean_env() plus the setup-only overrides. Merged on top, so every other
    variable (PATH, AGENTFLOW_DISPATCHED, proxies, UV_CACHE_DIR...) is kept."""
    return {**clean_env(), **SETUP_ENV_OVERRIDES}


def _run_setup(command: str, cwd: Path, timeout: float,
               env: dict | None = None) -> tuple[int, str]:
    """One provisioning step as a shell line in the worktree - the same shape
    verify's seams.run uses (recipe steps are shell strings, not argv). `env`
    merges on top of setup_env() - the venv-pool build uses it for
    UV_PROJECT_ENVIRONMENT."""
    done = subprocess.run(command, cwd=str(cwd), shell=True, capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, stdin=subprocess.DEVNULL,
                          creationflags=_NO_WINDOW, env={**setup_env(), **(env or {})})
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def _setup_cause(out: str) -> str | None:
    """The retryable cause class of a failed step's FULL output, or None.

    Delegates to setup_causes.classify - one pure function owns the recognised
    strings so the queue side and anything reading the same cause stay in
    step. The classifier reads the whole output, never the RunnerError tail:
    the real error usually sits above a trailing `help:` line, which is all
    the old last-line tail kept."""
    return setup_causes.classify(out)


def _error_tail(out: str, lines: int = 6) -> str:
    """The last `lines` non-empty output lines joined by ' | ' - enough of the
    tail for the Blocked note to name the real error, not just a final hint.
    uv echoes index URLs on failure, so credentials are masked first."""
    keep = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    tail = " | ".join(keep[-lines:]) or "no output"
    tail = re.sub(r"://[^/\s:@]+:[^/\s@]+@", "://***@", tail)
    return re.sub(r"([?&]\w*(?:token|key|secret|sig|auth)\w*=)[^&\s]+",
                  r"\1***", tail, flags=re.IGNORECASE)


def provision_worktree(repo_root: Path, workdir: Path, *, run=None) -> list[str]:
    """Run the worktree's setup commands as the dispatcher; return the commands run.

    The dispatcher runs these (git worktree/fetch/dep install) because the
    sandboxed run cannot: a smart-mode Devin that tries `git worktree add` or
    `uv sync` itself hits a confirmation prompt it can never answer and dies
    there (the refusal death this dispatcher's logs now classify, 2026-09-28).

    Fails closed: a step that exits non-zero or times out raises RunnerError
    naming the command - the dispatcher does not spawn a run it could not
    provision, because the run would just die on the same setup call. `run` is
    the test seam: (command, cwd, timeout_seconds) -> (exit_code, output); the
    pool build passes a 4th positional `env` dict, so a fake exercising the
    share path must accept it.

    A successful setup is followed by restore_venv_console, which undoes the
    PR #661 pythonw swap in an already-swapped venv (pythonw breaks subprocess
    tests with WinError 6; 2026-10-10). The venv is never swapped any more.
    """
    # The disk admission guard's "venv" check (Disk_Admission_Guard): refuse
    # before any setup command when the volume is critical - a RunnerError
    # here becomes the dispatcher's usual "setup failed before spawn" note.
    # Fail-open: an unreadable guard or loop config never stops provisioning.
    try:
        from agentflow_loop import config as loop_config, disk_guard
        ok, why = disk_guard.admit(loop_config.load(), "venv")
    except Exception:                                            # noqa: BLE001
        ok, why = True, ""
    if not ok:
        raise RunnerError(why)
    commands, timeouts = _provision_plan(repo_root, workdir)
    run = run or _run_setup
    # venv_pool owns the share decision: None when the feature is off (the
    # private plan below runs byte-for-byte as today, no note); (linked, note)
    # otherwise - linked means .venv is the pool junction and NO setup command
    # runs, unlinked is the private fallback and the note rides home in the
    # provisioning result. Sharing never blocks provisioning: any error in the
    # check falls back to the private plan.
    try:
        share = venv_pool.share_venv(repo_root, workdir, commands, build=run,
                                     timeout=PROVISION_TIMEOUT)
    except Exception:                                                    # noqa: BLE001
        share = (False, "venv-share skipped: share check errored")
    if share is not None and share[0]:
        return [share[1]]
    for i, command in enumerate(commands, 1):
        timeout = int(timeouts.get(f"setup {i}", timeouts.get("default", PROVISION_TIMEOUT)))
        try:
            code, out = run(command, workdir, timeout)
        except subprocess.TimeoutExpired:
            raise RunnerError(
                f"setup command {command!r} timed out after {timeout}s") from None
        except OSError as exc:
            raise RunnerError(f"setup could not run {command!r}: {exc}") from exc
        if code != 0:
            cause = _setup_cause(out)
            if cause is None:
                tail = (out or "").strip().splitlines() or ["no output"]
                raise RunnerError(
                    f"setup command {command!r} exited {code}: {tail[-1][:200]}")
            # The two transient setup deaths (the NTFS hardlink cap and a
            # connection reset) get exactly one retry through the same seam:
            # _run_setup forces copy mode on every attempt, so the hardlink
            # retry is a copy-mode retry and the reset retry a plain one. A
            # second failure raises with the cause class leading so it
            # survives service.py's 300-char Blocked-note cut.
            time.sleep(SETUP_RETRY_PAUSE)
            # Belt and braces on the hardlink retry: name copy mode on the uv
            # sync command itself, for the case where UV_LINK_MODE never
            # reaches uv (a recipe command's own shell, a uv process started
            # before the variable existed). A non-`uv sync` step and the
            # network retry re-run unchanged.
            retry_command = command
            if (cause == "setup-hardlink" and "--link-mode" not in command
                    and (command == "uv sync" or command.startswith("uv sync "))):
                retry_command = command + " --link-mode copy"
            try:
                code, out = run(retry_command, workdir, timeout)
            except subprocess.TimeoutExpired:
                raise RunnerError(
                    f"setup command {command!r} timed out after {timeout}s") from None
            except OSError as exc:
                raise RunnerError(f"setup could not run {command!r}: {exc}") from exc
            if code != 0:
                raise RunnerError(
                    f"[{cause}] setup command {command!r} exited {code} "
                    f"(after 1 retry): {_error_tail(out)[:900]}")
    if restore_venv_console(Path(workdir) / ".venv"):
        commands.append("venv console restored")
    if share is not None and commands:
        commands.append(share[1])
    return commands


#: Seconds a fresh dispatch gets to prove it stayed up. A CLI that exits inside this
#: window died at spawn (bad flag, missing config — both have happened), and without
#: the check the directive sat In progress forever with no signal.
SPAWN_CHECK_SECONDS = 3.0

#: The dedicated desktop every dispatch's process tree renders on. A name shared
#: across installs is fine — desktops are per-window-station and CreateDesktopW
#: opens the existing one rather than failing on a name collision.
_DESKTOP_NAME = "agentflow-dispatch"
_desktop_handle = None


def hidden_desktop() -> str | None:
    """The `WinSta0\\<desktop>` path that runs a whole process tree off the user's screen.

    CREATE_NO_WINDOW only hides the direct child's console — a console
    *grandchild* (devin.exe spawning powershell/cmd for a tool call) still gets
    a visible conhost window on the interactive desktop, which is what flashed
    on screen all morning 2026-09-23. A process started on a dedicated desktop
    takes every descendant's windows there instead — nothing reaches the user.

    Best-effort: any failure (non-Windows, a Windows edition without desktop
    APIs, access refused) returns None and the caller spawns without one.

    NOTE (2026-09-24): lpDesktop is inert through subprocess — CPython's
    _winapi.CreateProcess copies only dwFlags, wShowWindow and the std handles
    out of STARTUPINFO, so it never reaches Windows that way. As of
    2026-10-09 launch() gets the desktop onto the tree for real through
    _create_process's own CreateProcessW call; the subprocess fallback still
    relies on the hidden console alone.
    """
    if os.name != "nt":
        return None
    global _desktop_handle
    if _desktop_handle:
        return f"WinSta0\\{_DESKTOP_NAME}"
    try:
        user32 = ctypes.windll.user32
        user32.CreateDesktopW.argtypes = [
            wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID]
        user32.CreateDesktopW.restype = wintypes.HANDLE
        # DESKTOP_ALL_ACCESS. An existing name is opened, not an error, so the
        # first call in a process creates it and later calls reuse it; the
        # handle is kept for the process lifetime so the desktop outlives the
        # launching call (children reference it, but a held handle is certain).
        handle = user32.CreateDesktopW(_DESKTOP_NAME, None, None, 0, 0x000F01FF, None)
        if not handle:
            return None
        _desktop_handle = handle
        return f"WinSta0\\{_DESKTOP_NAME}"
    except Exception:
        return None


def hidden_startupinfo() -> "subprocess.STARTUPINFO | None":
    """STARTUPINFO that creates launch()'s new console hidden — None off Windows.

    STARTF_USESHOWWINDOW|SW_HIDE is what conhost honours for a CREATE_NEW_CONSOLE
    child. (lpDesktop is set too but is inert; see hidden_desktop.)
    """
    if os.name != "nt":
        return None
    try:
        si = subprocess.STARTUPINFO()
        desktop = hidden_desktop()
        if desktop:
            si.lpDesktop = desktop
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = subprocess.SW_HIDE
        return si
    except AttributeError:
        return None


# --- hidden-desktop spawn (Windows only) ------------------------------------
# lpDesktop is the one flag that confines a whole process tree: a child
# started on WinSta0\agentflow-dispatch renders every descendant window -
# consoles, dialogs, error popups - on a desktop the user never sees, so
# nothing in the run's tree can ever flash a window regardless of which exe
# or spawn flags a grandchild uses. CPython's subprocess drops lpDesktop
# (see hidden_desktop), so the desktop only takes effect through a real
# CreateProcessW call; this is that call, with the same handle/env plumbing
# launch() used to get from subprocess.

_STARTF_USESTDHANDLES = 0x00000100
_STARTF_USESHOWWINDOW = 0x00000001
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_SW_HIDE = 0
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 0x00000102
_INFINITE = 0xFFFFFFFF


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPCWSTR),
        ("lpDesktop", wintypes.LPCWSTR), ("lpTitle", wintypes.LPCWSTR),
        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", wintypes.LPVOID), ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
    ]


class _DesktopProcess:
    """The Popen-shaped slice launch()'s callers use: pid/poll/wait/terminate.

    Wraps the raw process handle CreateProcessW returns instead of a
    subprocess.Popen internals shim, so nothing depends on CPython's
    private layout. __del__ closes the handle; the watched process itself
    is unaffected - exitwatch holds its own handle for the exit code.
    """

    def __init__(self, handle: int, pid: int, args):
        self._handle = handle
        self.pid = pid
        self.args = args
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self.returncode is None:
            k = ctypes.windll.kernel32
            if k.WaitForSingleObject(self._handle, 0) == _WAIT_OBJECT_0:
                code = wintypes.DWORD()
                k.GetExitCodeProcess(self._handle, ctypes.byref(code))
                self.returncode = code.value
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        ms = _INFINITE if timeout is None else max(0, int(timeout * 1000))
        hit = ctypes.windll.kernel32.WaitForSingleObject(self._handle, ms)
        self.poll()
        if hit == _WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode

    def terminate(self) -> None:
        ctypes.windll.kernel32.TerminateProcess(self._handle, 1)

    kill = terminate

    def __del__(self):
        try:
            handle = getattr(self, "_handle", None)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                self._handle = None
        except Exception:                                                # noqa: BLE001
            pass                        # interpreter teardown may beat ctypes


def _env_block(env: dict[str, str]) -> str:
    """The double-null-terminated block CreateProcessW's lpEnvironment wants.

    Windows requires entries sorted case-insensitively."""
    items = sorted(env.items(), key=lambda kv: kv[0].upper())
    return "".join(f"{k}={v}\x00" for k, v in items) + "\x00"


def _create_process(command: list[str], cwd: Path, *, flags: int,
                    env: dict[str, str], stdin_handle, stdout_handle,
                    desktop: str) -> _DesktopProcess:
    """CreateProcessW honoring lpDesktop - the spawn hidden_desktop() is for.

    stdin_handle/stdout_handle are OS file handles (msvcrt.get_osfhandle)
    the caller already made inheritable; stdout doubles as stderr, matching
    launch()'s stdout=log, stderr=STDOUT shape. Raises OSError on failure -
    the caller falls back to the plain subprocess path."""
    kernel32 = ctypes.windll.kernel32
    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(si)
    si.lpDesktop = desktop
    si.dwFlags = _STARTF_USESTDHANDLES | _STARTF_USESHOWWINDOW
    si.wShowWindow = _SW_HIDE
    si.hStdInput = stdin_handle
    si.hStdOutput = stdout_handle
    si.hStdError = stdout_handle
    pi = _PROCESS_INFORMATION()
    cmdline = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
    envbuf = ctypes.create_unicode_buffer(_env_block(env))
    ok = kernel32.CreateProcessW(
        None, cmdline, None, None, True,
        flags | _CREATE_UNICODE_ENVIRONMENT,
        envbuf, str(cwd), ctypes.byref(si), ctypes.byref(pi))
    if not ok:
        raise ctypes.WinError()
    kernel32.CloseHandle(pi.hThread)
    return _DesktopProcess(int(pi.hProcess), int(pi.dwProcessId), command)


def _inheritable_os_handle(fd: int) -> int:
    """The Win32 HANDLE for a Python fd, marked inheritable for the child."""
    import msvcrt
    os.set_inheritable(fd, True)
    return msvcrt.get_osfhandle(fd)


def _gaming_flag() -> int:
    """0, or BELOW_NORMAL_PRIORITY_CLASS while this install's power mode is gaming.
    Lazy-imports agentflow_loop the same way admission._load_settings does; any
    failure (no install, unreadable config) is 0 - a missing signal never raises
    and never lowers priority by accident."""
    try:
        from agentflow_loop import config as loop_config, power as loop_power
        return loop_power.priority_flags(loop_config.load())
    except Exception:
        return 0


def launch(command: list[str], cwd: Path, log_path: Path, *,
           extra_env: dict | None = None) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    # A hidden console, not no console. Under CREATE_NO_WINDOW devin.exe had none,
    # so its own AllocConsole() - and every console tool it spawned - opened a new
    # *visible* window (conhost flashes all 2026-09-23). A process that already has
    # a console cannot allocate another, and its console children inherit it, so a
    # console created hidden (STARTUPINFO SW_HIDE) keeps the whole tree off screen.
    # Same fix as devin_cli_mcp.launch (PR #89). Windows Terminal as the default
    # terminal app ignores SW_HIDE; conhost must stay the default there.
    flags = subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0
    # Scheduled_Task_Priority: the run - and the pytest suites it spawns -
    # opts into BelowNormal; the tasks themselves moved to Normal (4).
    if os.name == "nt":
        flags |= subprocess.BELOW_NORMAL_PRIORITY_CLASS
    flags |= _gaming_flag()
    # run_env last: a worktree whose .venv junctions into the venv pool gets
    # UV_NO_SYNC=1 so the run's `uv run` can never sync - never mutate - the
    # shared pool; a private .venv adds nothing.
    env = {**clean_env(), **NO_BROWSER_ENV, **(extra_env or {}),
           **venv_pool.run_env(cwd)}
    with open(log_path, "w", encoding="utf-8") as log_file:
        process = _launch_hidden(command, cwd, log_file, flags=flags, env=env)
    return process


def _launch_hidden(command: list[str], cwd: Path, log_file, *, flags: int,
                   env: dict[str, str]):
    """One spawn, best invisibility available: hidden desktop, else hidden console.

    The desktop path (CreateProcessW + lpDesktop) confines the run's ENTIRE
    tree - every console-subsystem grandchild's window renders on the
    agentflow-dispatch desktop and can never reach the screen. When the
    desktop or the spawn itself fails, degrade to today's hidden console
    (CREATE_NEW_CONSOLE + SW_HIDE through subprocess) and say so in the run's
    own log - never an invisible failure."""
    desktop = hidden_desktop() if os.name == "nt" else None
    if desktop:
        nul_fd = None
        try:
            nul_fd = os.open("NUL", os.O_RDONLY)
            return _create_process(
                command, cwd, flags=flags, env=env,
                stdin_handle=_inheritable_os_handle(nul_fd),
                stdout_handle=_inheritable_os_handle(log_file.fileno()),
                desktop=desktop)
        except OSError as exc:
            log_file.write("[runner] hidden-desktop spawn failed "
                           f"({exc}); hidden console instead\n")
            log_file.flush()
        finally:
            if nul_fd is not None:
                os.close(nul_fd)
    return subprocess.Popen(
        command,
        cwd=str(cwd),
        stdout=log_file,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        creationflags=flags,
        env=env,
        startupinfo=hidden_startupinfo(),
    )


def _run_on_desktop(command: list[str], cwd: Path, *, flags: int,
                    env: dict[str, str], timeout: float,
                    desktop: str) -> str | None:
    """capture_output for the hidden-desktop spawn: stdout via a temp file.

    CreateProcessW wants an inheritable HANDLE for stdout, not a PIPE
    object, so the listing lands in a TemporaryFile and is read back after
    the wait. None on timeout or nonzero exit - the run itself failed, so
    there is nothing to retry; an OSError from the spawn propagates so the
    caller degrades to the hidden-console subprocess like _launch_hidden."""
    nul_fd = None
    try:
        with tempfile.TemporaryFile() as out_file:
            nul_fd = os.open("NUL", os.O_RDONLY)
            proc = _create_process(
                command, cwd, flags=flags, env=env,
                stdin_handle=_inheritable_os_handle(nul_fd),
                stdout_handle=_inheritable_os_handle(out_file.fileno()),
                desktop=desktop)
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                return None
            if proc.returncode != 0:
                return None
            out_file.seek(0)
            return out_file.read().decode("utf-8", errors="replace")
    finally:
        if nul_fd is not None:
            os.close(nul_fd)


def _run_hidden(command: list[str], cwd: Path, *, flags: int,
                env: dict[str, str], timeout: float) -> str | None:
    """subprocess.run(capture_output) under _launch_hidden's degrade chain.

    devin_sessions needs stdout back, so it can't share _launch_hidden's
    log-file spawn - this is the same chain for a captured run: the hidden
    desktop when it exists (subprocess.run drops lpDesktop exactly like
    Popen does), the hidden console otherwise or when the desktop spawn
    fails. None on any failure - callers answer []."""
    desktop = hidden_desktop() if os.name == "nt" else None
    if desktop:
        try:
            return _run_on_desktop(command, cwd, flags=flags, env=env,
                                   timeout=timeout, desktop=desktop)
        except OSError:
            pass                        # degrade to the hidden console below
    try:
        proc = subprocess.run(
            command, cwd=str(cwd), capture_output=True, text=True,
            timeout=timeout, env=env, creationflags=flags,
            startupinfo=hidden_startupinfo())
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def devin_sessions(workdir: Path, cli: str, *, timeout: float = 30.0) -> list[dict]:
    """`devin list --format json` in a worktree; [] on any failure.

    The nudge path needs the run's session id and this is the only non-interactive
    listing the CLI offers (`devin list` alone opens a picker). A session outside
    this cwd is invisible — the CLI scopes the listing to the working directory,
    which is exactly the worktree scoping the nudge wants.
    """
    # Same hidden spawn as launch(): a console-less devin.exe allocates a
    # visible console of its own, so the listing needs CREATE_NEW_CONSOLE -
    # and on the dispatch desktop its whole tree renders where the user
    # never sees it.
    flags = subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0
    out = _run_hidden([cli, "list", "--format", "json"], workdir,
                      flags=flags, env=clean_env(), timeout=timeout)
    if out is None:
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []
    return [s for s in data if isinstance(s, dict) and s.get("id")]


def latest_session(sessions: list[dict]) -> dict | None:
    """The most recently active session record, or None."""
    if not sessions:
        return None
    return max(sessions, key=lambda s: s.get("last_activity_at") or 0)


def build_resume_command(cli: str, session_id: str, prompt: str,
                         devin_config: Path | None = None,
                         permission_mode: str | None = None) -> list[str]:
    """`devin --resume <id> -p <prompt>` — the Phase-1 nudge: continue an ended
    session with a new prompt, in the same worktree and under the same per-run
    config the original dispatch used. `permission_mode` keeps the resumed leg
    on the mode the run record says the dispatch launched with."""
    command = [cli, "--resume", session_id, "-p", prompt,
               "--permission-mode", permission_mode or config.DEVIN_PERMISSION_MODE,
               "--respect-workspace-trust", "false"]
    if devin_config is not None:
        command += ["--config", str(devin_config)]
    return command


def nudge_record(record: dict, workdir: Path, cli: str, prompt: str, log_path: Path,
                 *, sessions_fn=None, launch_fn=None) -> dict:
    """Resume a dead Devin run's session in its worktree.

    Refuses ({"error": ...}) when the record's process is still alive — nudging a
    live run is Phase-2 ACP steering, not resume — and when `devin list` in the
    worktree finds no session to resume. On success returns {"pid", "session",
    "log_path"}; the caller records the run and the queue note.
    """
    if record_alive(record):
        return {"error": f"run is still alive (pid {record.get('pid')}); "
                         "nudge is for dead/Blocked runs"}
    sessions_fn = sessions_fn or devin_sessions
    session = latest_session(sessions_fn(workdir, cli))
    if session is None:
        return {"error": f"no devin session found in {workdir}; nothing to resume"}
    # The original dispatch's per-run config lives beside its log as
    # <name>.devin.json (service writes log_path.with_suffix(".devin.json")) —
    # reusing it keeps the resumed session under the same sandbox the run had.
    devin_config = None
    if record.get("log"):
        candidate = Path(record["log"]).with_suffix(".devin.json")
        if candidate.exists():
            devin_config = _rule_refreshed_config(candidate, workdir, record, log_path)
    command = build_resume_command(cli, str(session["id"]), prompt, devin_config,
                                   permission_mode=record.get("permission_mode"))
    launch_fn = launch_fn or launch
    process = launch_fn(command, workdir, log_path)
    return {"pid": process.pid, "session": str(session["id"]), "log_path": str(log_path)}


#: The per-run push entries _push_grant writes: literals scoped to the run's
#: own directive/* branch plus the denies closing every extension of them.
#: They live only in the run's file, never in devin_rules.json, so a
#: snapshot-vs-live comparison must set them aside - a global-set diff would
#: read them as dropped denies forever and the refresh could never fire.
_PER_RUN_PUSH_PREFIXES = (
    "exec(git push origin directive/",
    "exec(git push -u origin directive/",
    "exec(uv run agentflow publish branch directive/",
)
_PER_RUN_PUSH_RE = re.compile(
    r"^Exec\((?:git push (?:-u )?origin |uv run agentflow publish branch )"
    r"(directive/[a-z0-9][a-z0-9-]*)\)$")


def _per_run_push(rule: str) -> bool:
    """Is this rule one of the per-run push literals _push_grant writes?"""
    lowered = rule.lower()
    return any(lowered.startswith(p) for p in _PER_RUN_PUSH_PREFIXES)


def _snapshot_push_branch(allow) -> str | None:
    """The directive/* branch the snapshot's push grant was written for, so a
    refresh regenerates exactly the grant the run was dispatched with - never
    a new one (an install whose publish path changed gets the CURRENT form of
    the same branch's grant, nothing more)."""
    for rule in allow:
        match = _PER_RUN_PUSH_RE.match(str(rule))
        if match:
            return match.group(1)
    return None


def _snapshot_extra_env(raw: dict) -> dict:
    """The env the original dispatch injected into the run's directive-queue
    MCP registration (the mailbox vars) - everything except the two keys
    write_devin_config always sets itself."""
    try:
        env = raw["mcpServers"]["directive-queue"]["env"]
    except (TypeError, KeyError):
        return {}
    if not isinstance(env, dict):
        return {}
    return {k: v for k, v in env.items() if k not in ("DQ_ACTOR", "WORKSPACE_ROOT")}


def _refresh_extra_grants(record: dict) -> list[str]:
    """The per-run extras a refresh layers back on top of the live rules.

    The directive's CURRENT declared needs, re-vetted one rule at a time - the
    same posture recover._declared_needs takes on the supervisor's resume path,
    where a bad declaration never widens the resume - plus the recorded pytest
    basetemp's Write/Read pair when the run record carries one.
    """
    grants: list[str] = []
    repo, filename = record.get("repo"), record.get("file")
    if repo and filename:
        try:
            text = (config.WORKSPACE_ROOT / str(repo) / "docs" / "directives"
                    / str(filename)).read_text(encoding="utf-8")
            needs = sandbox.parse_needs(text).rules
        except Exception:
            needs = []
        for rule in needs:
            if sandbox.copy_target(rule) or sandbox.download_url(rule):
                continue
            try:
                if not sandbox.validate([rule]):
                    grants.append(rule)
            except Exception:
                continue
    basetemp = record.get("basetemp")
    if basetemp:
        grants += [f"Write({basetemp})", f"Read({basetemp})"]
    return grants


def _rule_refreshed_config(snapshot: Path, workdir: Path, record: dict,
                           log_path: Path) -> Path:
    """The config a resumed run launches under: `snapshot` unchanged, or a
    refreshed sibling beside the nudge's own log when the live rule set moved.

    Class-(d) of the 2026-09-26 evidence review (74/452, 16.4%): a nudge
    re-uses the .devin.json written at dispatch, so a run resumed after a rule
    was added mid-week is still refused on the command that rule now grants.
    Opt-in behind [queue] rule_refresh; dry-run by default
    (rule_refresh_dry_run) so installs watch what it would do before it writes.
    The original file is never rewritten - the refreshed config lands beside
    the nudge's log, the same log<->config pairing a fresh dispatch writes, so
    a later nudge chains onto the current file rather than the stale one. Any
    failure falls back to the snapshot: a refresh problem must not cost the
    resume.
    """
    if not config.rule_refresh_enabled():
        return snapshot
    try:
        raw = json.loads(snapshot.read_text(encoding="utf-8"))
        perms = raw.get("permissions", {}) if isinstance(raw, dict) else {}
        if not isinstance(perms, dict):
            return snapshot
        snap_allow = perms.get("allow")
        snap_deny = perms.get("deny")
    except (OSError, ValueError):
        return snapshot
    if not isinstance(snap_allow, list) or not isinstance(snap_deny, list):
        return snapshot
    live_allow, live_deny = config.load_devin_rules()
    snap_deny_global = [r for r in snap_deny if not _per_run_push(r)]
    if not rule_refresh.refresh_needed(snap_allow, snap_deny_global,
                                       live_allow, live_deny):
        dropped = sorted(set(snap_deny_global) - set(live_deny))
        if dropped:
            log.info("rule refresh skipped: the snapshot holds deny rules the "
                     "live set dropped: %s", dropped)
        return snapshot
    added, _removed = rule_refresh.stale(snap_allow, snap_deny_global,
                                         live_allow, live_deny)
    if config.rule_refresh_dry_run():
        log.info("rule refresh would add: %s", added)
        return snapshot
    dest = log_path.with_suffix(".devin.json")
    repo = record.get("repo")
    try:
        write_devin_config(dest, workdir, extra_allow=_refresh_extra_grants(record),
                           branch=_snapshot_push_branch(snap_allow),
                           repo_root=(config.WORKSPACE_ROOT / str(repo)) if repo else workdir,
                           repo=repo, extra_env=_snapshot_extra_env(raw))
    except (RunnerError, OSError) as exc:
        log.warning("rule refresh failed (%s); resuming on the existing config", exc)
        return snapshot
    log.info("rule refresh added %s -> %s", added, dest.name)
    return dest


def log_tail(log_path: Path, limit: int = 400) -> str:
    """The last `limit` chars of a dispatch log; '' when it is missing or empty."""
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text[-limit:]


#: What a dispatch log's last words mean. The CLI reports that *a* tool call was rejected
#: but never which one, so a policy gap is invisible in the log it caused; naming the class
#: of failure is what makes "exited without reporting" actionable at all.
_LOG_DIAGNOSES = (
    ("credit balance is too low",
     "auth: the run used an API key with no credit instead of the Max login"),
)

#: The refusal marker is the SHORT form on purpose: it covers smart-mode's full
#: "rejected a tool call that requires confirmation" and the clipped near-variant
#: "rejected a tool call" printed without the reason - the same death class
#: (2026-09-28, mail #1073/#1074).
_REFUSAL_MARKER = "rejected a tool call"
_REFUSAL_DIAGNOSIS = ("blocked by permission policy: a tool call needed confirmation and "
                      "the run ended there (the CLI does not record which command)")

#: A Tower session logged this immediately before every exec got auto-rejected
#: (decision=None from a dropped permission stream) - a transport failure, not a real
#: refusal. Position, not just presence, tells it apart from the refusal above: the
#: transport story is "SSE drop, then everything after it auto-rejects", so the SSE
#: marker must come BEFORE the terminal rejection (or stand as the last act itself).
#: devin-overseer's 2026-09-26 review of sessions.db found the SSE line can also be a
#: coincident symptom sitting after a genuine rule refusal that has nothing to do with
#: it - a later SSE line must not retroactively wave a real refusal away as transient.
_SSE_DROP_MARKER = "sse stream error"
_SSE_DROP_DIAGNOSIS = "Devin permission stream dropped (backend transport); transient - resume"

#: What may sit between a dead run's last act and EOF without disproving it: blank
#: lines, more rejection lines (a refusal-death often ends in a wall of them) and
#: "sse stream error" transport noise. Any other line means the run wrote real output
#: after the marker - it survived, and the marker is not the death.
_NOISE_AFTER_DEATH = (_REFUSAL_MARKER, _SSE_DROP_MARKER)

#: The line refusals.record appends to a refusal-terminal dispatch log. The
#: marker text is load-bearing in both directions: it must contain the literal
#: _REFUSAL_MARKER so the appended line reads as noise to _terminal_position
#: (a refusal wall often ends in more rejection lines), and it must be
#: strippable by _without_postmortem so it can never move the terminal anchor
#: (an "sse stream error" line between the real rejection and the post-mortem
#: must not read as a transport drop).
_POSTMORTEM_PREFIX = "postmortem:"


def _without_postmortem(text: str) -> str:
    """`text` minus the post-mortem lines record-keeping appends."""
    return "\n".join(line for line in text.splitlines()
                     if not line.lstrip().startswith(_POSTMORTEM_PREFIX))


def _terminal_position(text: str, marker: str) -> int:
    """The offset of marker's last occurrence when it is the log's last act - nothing
    after its own line but noise (_NOISE_AFTER_DEATH) - else -1.

    The anchor exists because a rejected call is not always terminal: the
    Economics_Report run worked 25 minutes past one before vanishing mid-pytest
    (mail #1073). There is no completion trailer in a dispatch log - success is
    recorded through the directive's own status report - so the proxy is position:
    a run that ended on the rejection wrote nothing real after it.
    """
    at = text.rfind(marker)
    if at == -1:
        return -1
    end = text.find("\n", at)
    tail = text[end + 1:] if end != -1 else ""
    for line in tail.splitlines():
        stripped = line.strip()
        if stripped and not any(noise in stripped for noise in _NOISE_AFTER_DEATH):
            return -1
    return at


def postmortem_line(described) -> str:
    """The one appended line naming what was refused; the generic phrasing when
    nothing could be recovered."""
    calls = [str(c) for c in described if str(c).strip()]
    first = calls[0] if calls else "a tool call (arguments not captured)"
    more = f" (+{len(calls) - 1} more)" if len(calls) > 1 else ""
    return f"{_POSTMORTEM_PREFIX} {_REFUSAL_MARKER} was: {first}{more}"


def refusal_terminal(log_path) -> bool:
    """diagnose_log's own verdict is the refusal diagnosis (gates the append)."""
    return bool(log_path) and diagnose_log(log_path) == _REFUSAL_DIAGNOSIS


def append_postmortem(log_path, described) -> None:
    """Append postmortem_line to a refusal-terminal dispatch log, once. Never
    raises; a missing/unwritable log, or one already carrying the prefix,
    writes nothing."""
    try:
        path = Path(log_path)
        if not refusal_terminal(path):
            return
        text = path.read_text(encoding="utf-8", errors="replace")
        if _POSTMORTEM_PREFIX in text:
            return
        sep = "" if (not text or text.endswith("\n")) else "\n"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{sep}{postmortem_line(described)}\n")
    except Exception:
        return


def diagnose_log(log_path: Path) -> str | None:
    """Why a dispatch run stopped, read from its log, or None if nothing is recognised."""
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace").lower()
    except (OSError, TypeError):
        return None
    text = _without_postmortem(text)
    refusal_at = _terminal_position(text, _REFUSAL_MARKER)
    if refusal_at != -1:
        # A transport drop before the terminal rejection made every later call
        # auto-reject: the drop is the real diagnosis, not the refusal it caused.
        sse_at = text.find(_SSE_DROP_MARKER)
        if sse_at != -1 and sse_at < refusal_at:
            return _SSE_DROP_DIAGNOSIS
        return _REFUSAL_DIAGNOSIS
    if _terminal_position(text, _SSE_DROP_MARKER) != -1:
        return _SSE_DROP_DIAGNOSIS
    for marker, diagnosis in _LOG_DIAGNOSES:
        if marker in text:
            return diagnosis
    return None


def gate_rejection(log_path) -> str | None:
    """The refused call's name when a run's last act was the non-interactive
    gate rejection, or None — the Dispatch_Permission_Policy classification.

    The log says only THAT a call was rejected; the name comes from the
    post-mortem line refusals.record appended earlier, else the generic
    phrasing. A log that does not end on the rejection marker is not a gate
    death at all (the run worked past it)."""
    if not log_path or diagnose_log(log_path) != _REFUSAL_DIAGNOSIS:
        return None
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except (OSError, TypeError):
        return "a tool call"
    for line in reversed(text.splitlines()):
        stripped = line.lstrip()
        if stripped.startswith(_POSTMORTEM_PREFIX):
            return stripped.split("was:", 1)[-1].strip() or "a tool call"
    return "a tool call"


def mark_gate_rejected(record: dict, tool: str) -> dict | None:
    """Stamp `gate_rejected: <tool>` on the latest run record: the field the
    sweep's retry gate and doctor read. Append-only like record_run — the
    stamped copy is a new runs.jsonl line last_runs() folds in place; a
    record already carrying the field for the same pid is left as one line.
    Never raises; None when the write could not land."""
    try:
        stamped = {**record, "gate_rejected": str(tool or "a tool call"),
                   "gate_rejected_at": datetime.now().isoformat(timespec="seconds")}
        if record.get("gate_rejected") == stamped["gate_rejected"]:
            return stamped
        config.DISPATCH_LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(config.DISPATCH_LOG_DIR / "runs.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(stamped) + "\n")
        return stamped
    except Exception:                                                    # noqa: BLE001
        return None


def diagnose_run(repo: str, file: str, log_path) -> str | None:
    """diagnose_log plus the refused commands Devin's session store recorded,
    led by the exit watcher's evidence when <log>.exit.json exists.

    The exit record goes first: 'process exited 0xC0000017 at 02:55:31
    (peak 6140 MB RSS, 1.9 GB RAM free)' is the fact everything after it
    explains. A missing or malformed file adds nothing, never an error.
    devin_cli_mcp is imported lazily: the queue must keep working on an install
    without it, and a missing or unreadable store reads as no refusals, never as
    an error.
    """
    diagnosis = diagnose_log(log_path) if log_path else None
    evidence = exitwatch.evidence_line(log_path)
    try:
        from devin_cli_mcp import registry
        lines = registry.refused_for(repo, file)
    except Exception:
        lines = []
    if not lines:
        return f"{evidence}; {diagnosis}" if evidence and diagnosis else (evidence or diagnosis)
    refused = f"refused: {lines[0]}"
    if len(lines) > 1:
        refused += f" (+{len(lines) - 1} more)"
    combined = f"{refused}; {diagnosis}" if diagnosis else refused
    return f"{evidence}; {combined}" if evidence else combined


def _free_ram_gb() -> float:
    """Free RAM through agentflow_loop, lazy like _gaming_flag's loop import;
    raises to the caller's guard when the loop package is not installed."""
    from agentflow_loop import resources
    return round(float(resources.free_ram_gb()), 1)


def _spawn_facts() -> dict:
    """The evidence a dispatch measured and discarded: free RAM at spawn
    (admission sampled it moments ago and threw it away; a fresh sample here is
    the honest one) and how many recorded runs are still live - the concurrency
    half of a memory-pressure verdict when several pids die in the same window.

    Both keys are additive. An unmeasurable source omits its key, never fails
    the record - same guarded posture as _gaming_flag."""
    facts = {}
    try:
        facts["free_ram_gb"] = _free_ram_gb()
    except Exception:
        pass
    try:
        facts["runs_alive"] = sum(1 for record in last_runs().values() if record_alive(record))
    except Exception:
        pass
    return facts


def record_run(repo: str, filename: str, agent: str, pid: int, log_path: Path,
               extra: dict | None = None) -> None:
    """Append one JSON-line run record so an exited-without-reporting run can later be detected.
    `extra` adds fields (the run's agent_id, parent_id and agent type) - never replaces one.
    _spawn_facts then stamps free_ram_gb + runs_alive at dispatch - additive too."""
    config.DISPATCH_LOG_DIR.mkdir(parents=True, exist_ok=True)
    proc_started = _proc_started(pid)
    if proc_started is None:
        time.sleep(0.2)            # the creation time races the launch; retry once
        proc_started = _proc_started(pid)
    record = {
        "repo": repo,
        "file": filename,
        "agent": agent,
        "pid": pid,
        "proc_started": proc_started,
        "started": datetime.now().isoformat(timespec="seconds"),
        "log": str(log_path),
    }
    record = {**{k: v for k, v in (extra or {}).items() if k not in record}, **record}
    record.update(_spawn_facts())
    runs_path = config.DISPATCH_LOG_DIR / "runs.jsonl"
    with open(runs_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def last_runs() -> dict[tuple[str, str], dict]:
    """Most recent run record per (repo, filename), keyed lowercase. Missing file -> {}."""
    runs_path = config.DISPATCH_LOG_DIR / "runs.jsonl"
    if not runs_path.exists():
        return {}
    result: dict[tuple[str, str], dict] = {}
    for line in runs_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
            key = (str(record["repo"]).lower(), str(record["file"]).lower())
        except (json.JSONDecodeError, KeyError, TypeError):
            continue
        result[key] = record
    return _follow_resumed(result)


# A resume that is not the same run: a Devin record this much older than ours is another attempt.
_RESUME_SKEW = timedelta(minutes=5)
_FOLLOW_WITHIN = timedelta(hours=24)


def _follow_resumed(result: dict[tuple[str, str], dict], now: datetime | None = None,
                    devin_records=None) -> dict[tuple[str, str], dict]:
    """Point a Devin run record at the process that is actually running it.

    devin_cli_mcp's watch supervisor resumes a refused run by launching devin.exe again under
    a NEW pid and saving that pid in its own run store - runs.jsonl keeps the first, dead one.
    Every consumer (the tick's running count, dispatch admission, the dead-run check) then saw
    a finished run: on 2026-09-24 the Tower admitted a second Devin run at
    max_concurrent_agents=1 a minute after the supervisor relaunched the first. So: a recent
    Devin record whose pid is dead, whose directive the supervisor holds as running under a
    live pid it launched at or after ours, reads as that pid. Anything unreadable leaves the
    record as it was (devin_cli_mcp is optional, like diagnose_run)."""
    now = now or datetime.now()
    stale = [k for k, r in result.items() if r.get("agent") in DEVIN_AGENTS and _recent(r, now)
             and not _alive(r)]
    if not stale:
        return result
    try:
        if devin_records is None:
            from devin_cli_mcp import runs as devin_runs
            devin_records = devin_runs.all_records()
        latest: dict[tuple[str, str], object] = {}
        for rec in devin_records:
            key = (str(rec.repo).lower(), str(rec.directive).lower())
            if key not in latest or str(rec.started) > str(latest[key].started):
                latest[key] = rec
    except Exception:
        return result
    for key in stale:
        ours, cur = result[key], latest.get(key)
        if cur is None or getattr(cur, "state", "") != "running" or not getattr(cur, "pid", 0):
            continue
        try:
            if int(cur.pid) == int(ours.get("pid") or 0):
                continue
            if datetime.fromisoformat(str(cur.started)).replace(tzinfo=None) < \
                    datetime.fromisoformat(str(ours["started"])).replace(tzinfo=None) - _RESUME_SKEW:
                continue                                  # an older attempt, not this run's resume
        except (KeyError, TypeError, ValueError):
            continue
        if not pid_alive(int(cur.pid)):
            continue
        result[key] = {**ours, "pid": int(cur.pid), "proc_started": _proc_started(int(cur.pid)),
                       "resumed_from_pid": ours.get("pid")}
    return result


def _recent(record: dict, now: datetime) -> bool:
    try:
        return now - datetime.fromisoformat(str(record["started"])).replace(tzinfo=None) < _FOLLOW_WITHIN
    except (KeyError, TypeError, ValueError):
        return False


# A record with no proc_started (written before start times were recorded) can only be
# checked by pid, and Windows reuses pids: laptop relay #61 found `runs` listing records from
# 09-20..09-23 as live, a different set on each call. Nothing a dispatch starts runs this long
# unattended, so past it an unprovable record is a reused pid, not a run.
UNVERIFIED_MAX_HOURS = 6


def claude_lane_counts(last_runs_fn=None, pid_check=None, now: datetime | None = None
                       ) -> dict[str, int]:
    """Live queue-dispatched Claude runs by lane, e.g. {"sonnet": 2, "haiku": 1}.

    The half of the allowance counter the in-session agent gate cannot see:
    agent-leases.json only covers Agent-tool spawns, so admission and the gate
    both fold this in on top of leases.counts (Claude_Model_Lanes §3.3). A
    record with no `lane` field predates lanes and is skipped — guessing one
    would double-charge a run the lease file may already hold.
    """
    reads = last_runs_fn or last_runs
    out: dict[str, int] = {}
    for record in (reads() or {}).values():
        if record.get("agent") not in CLAUDE_AGENTS:
            continue
        if not record_alive(record, pid_check, now):
            continue
        lane = record.get("lane")
        if lane:
            out[str(lane)] = out.get(str(lane), 0) + 1
    return out


def record_alive(record: dict, pid_check=None, now: datetime | None = None) -> bool:
    """A run record's process is alive: pid and start time match, or - for a record without
    a start time - the pid is live and the record is younger than UNVERIFIED_MAX_HOURS."""
    pid_check = pid_check or pid_alive
    try:
        pid = int(record.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or not pid_check(pid, record.get("proc_started")):
        return False
    if record.get("proc_started") is not None:
        return True
    try:
        started = datetime.fromisoformat(str(record.get("started"))).replace(tzinfo=None)
    except (TypeError, ValueError):
        return False
    return (now or datetime.now()) - started < timedelta(hours=UNVERIFIED_MAX_HOURS)


def _alive(record: dict) -> bool:
    try:
        pid = int(record.get("pid") or 0)
        return pid > 0 and pid_alive(pid, record.get("proc_started"))
    except (TypeError, ValueError):
        return False


_kernel32 = None


def _get_kernel32():
    """WinDLL handle with argtypes/restype set once — OpenProcess returns a 64-bit
    HANDLE that ctypes truncates to a 32-bit int without an explicit restype."""
    global _kernel32
    if _kernel32 is None:
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        dll.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        dll.OpenProcess.restype = wintypes.HANDLE
        dll.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        dll.GetExitCodeProcess.restype = wintypes.BOOL
        dll.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        dll.GetProcessTimes.restype = wintypes.BOOL
        dll.CloseHandle.argtypes = [wintypes.HANDLE]
        dll.CloseHandle.restype = wintypes.BOOL
        _kernel32 = dll
    return _kernel32


def _proc_started(pid: int) -> float | None:
    """Live process's creation time as a Unix epoch float, or None if unreadable."""
    if os.name == "nt":
        kernel32 = _get_kernel32()
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            creation, exit_t, kernel_t, user_t = (wintypes.FILETIME() for _ in range(4))
            if not kernel32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_t),
                                             ctypes.byref(kernel_t), ctypes.byref(user_t)):
                return None
            ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            return (ticks - 116444736000000000) / 10_000_000  # FILETIME epoch 1601 -> Unix 1970
        finally:
            kernel32.CloseHandle(handle)
    return _proc_started_posix(pid)


def _proc_started_posix(pid: int) -> float | None:
    """POSIX creation time as a Unix epoch float from /proc (Linux); None where
    /proc is absent or unreadable - an unset proc_started stays safe (§3.2)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        # Field 22 (starttime, clock ticks since boot); comm (field 2) may hold spaces.
        ticks = int(stat.rsplit(")", 1)[1].split()[19])
        btime = next(int(line.split()[1]) for line in
                     Path("/proc/stat").read_text(encoding="utf-8").splitlines()
                     if line.startswith("btime "))
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration, AttributeError):
        return None


def pid_alive(pid: int, proc_started: float | None = None) -> bool:
    """Live AND (if proc_started given) its creation time still matches within 5s —
    a reused pid fails even though the pid itself is live. proc_started=None (older
    records) keeps the old pid-only behaviour. Never os.kill on Windows — it kills there."""
    if os.name == "nt":
        kernel32 = _get_kernel32()
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            if exit_code.value != 259:  # STILL_ACTIVE
                return False
        finally:
            kernel32.CloseHandle(handle)
    else:
        # kill(0, 0) signals our own process group and kill(-n, 0) a group, so both
        # "succeed": a record with pid 0 (none recorded) read as a live run. No real
        # process has pid <= 0.
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except OSError:
            return False
    if proc_started is not None:
        live_started = _proc_started(pid)
        if live_started is None or abs(live_started - proc_started) > 5:
            return False
    return True
