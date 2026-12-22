"""`agentflow setup` — the first-run wizard (Newcomer-friendly install).

Interactive, idempotent, re-runnable: an existing agentflow.toml's values become
the defaults shown in brackets. It asks three questions (install name, workspace
root, GitHub owner) and detects everything else — agent CLIs on PATH, model keys
in the environment — then writes agentflow.toml itself, offers to register the
directive-queue MCP with each detected CLI, registers the pulse + web scheduled
tasks, and ends with doctor's verdict.

Every collective/board/peer knob is written OFF or absent (isolation note
2026-09-23): a fresh install contacts nobody else's collective. Secrets never
enter the toml — a pasted free-tier key goes to a dotenv-style file under
state_dir that the generated config references by path.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tomllib
from pathlib import Path

from agentflow_loop import accounts, config, config_backups
from agentflow_loop.config import REPO_ROOT
from agentflow_loop.doctor import AGENT_CLIS, AGENT_HINTS, KEY_VARS

_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

SECRETS_FILE = "secrets.env"


def _fwd(path) -> str:
    """Forward-slash paths - a backslash path makes `claude mcp add` fail on
    some CLI versions (the Tower bug, 2026-09-21)."""
    return str(path).replace("\\", "/")


def _ask(ask, prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        answer = ask(f"{prompt}{suffix}: ").strip()
    except EOFError:
        answer = ""
    return answer or default


def _yes(ask, prompt: str, default: bool = True) -> bool:
    try:
        answer = ask(f"{prompt} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    except EOFError:
        return default
    return default if not answer else answer.startswith("y")


def _hostname() -> str:
    name = re.sub(r"[^a-z0-9-]+", "-", socket.gethostname().lower()).strip("-")
    return name or "my-install"


def _default_state_dir(env, name: str) -> Path:
    base = env.get("LOCALAPPDATA") or str(Path.home() / ".local" / "state")
    return Path(base) / "AgentFlow" / name


def _read_existing(path: Path) -> dict:
    """The current agentflow.toml as a dict; {} when absent or unreadable."""
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"  existing {path} unreadable ({exc}); starting fresh")
        return {}


def detect_clis(which, devin_default: str | None = None) -> dict:
    """PATH lookup per agent CLI; devin also gets its install-path fallback."""
    found = {cli: which(cli) for cli in AGENT_CLIS}
    if not found["devin"]:
        fallback = devin_default if devin_default is not None else config._default_devin_cli()
        if fallback and Path(fallback).is_file():
            found["devin"] = str(fallback)
    return found


def write_secret(path: Path, key: str, value: str) -> None:
    """Merge one KEY=value line into the dotenv-style secrets file."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    lines = [l for l in lines if l.partition("=")[0].strip() != key]
    lines.append(f"{key}={value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _key_var(key: str) -> str:
    return "GROQ_API_KEY" if key.startswith("gsk_") else "OPENROUTER_API_KEY"


def _ensure_gitignored(state_dir: Path) -> None:
    marker = state_dir / ".gitignore"
    try:
        lines = marker.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    if SECRETS_FILE not in lines:
        marker.write_text("\n".join(lines + [SECRETS_FILE]) + "\n", encoding="utf-8")


def render_toml(*, name: str, workspace: Path, state_dir: Path, owner: str,
                approver: str, secrets_file: Path, auth_method: str, org_id: str,
                team_id: str, api_key_env: str = "", devin_cli: str = "",
                delegate: str = "") -> str:
    """The generated agentflow.toml. Isolation by construction: every
    collective/board/peer knob is OFF or absent. `delegate` names the overseer
    delegate this install's Claude session registers as; it writes the
    [queue] opt-in so that session can mark merged work Done from its first beat."""
    lines = [
        "# agentflow.toml - written by `agentflow setup`. Safe to re-run: your",
        "# answers become the defaults in brackets. Identities and settings only -",
        "# keys and tokens live in secrets_file, never in this file.",
        "",
        "[install]",
        f'name         = "{name}"',
        f'workspace    = "{_fwd(workspace)}"',
        f'state_dir    = "{_fwd(state_dir)}"',
        f'github_owner = "{owner}"',
        f'secrets_file = "{_fwd(secrets_file)}"   # created only if you pasted a key',
        "",
        "[approvers]",
        f'humans = ["{approver}"]',
        "",
        "[repos]",
        'protected = []        # opt-in guard; no repo is protected by default (2026-10-12)',
        "",
        "[accounts.claude]",
        f'auth_method = "{auth_method}"   # the exact authMethod `claude auth status` prints',
        f'org_id      = "{org_id}"',
        f'api_key_env = "{api_key_env}"',
        "",
        "[accounts.devin]",
        f'team_id = "{team_id}"',
        "",
    ]
    if devin_cli:
        lines += ["[cli]", f'devin = "{_fwd(devin_cli)}"   # found off PATH', ""]
    if delegate:
        lines += ["[queue]", "delegate = true",
                  f'delegates = ["{delegate}"]   # this install\'s interactive overseer session', ""]
    lines += [
        "[schedule]",
        "tick_minutes = 30",
        'quiet_hours  = "22:00-07:00"',
        "",
        "[pulse]",
        'levels = ["liveness", "flow", "attention", "full"]',
        'tasks  = ["AgentFlow Web"]       # liveness restarts the site if it dies',
        "",
        "# Isolation: this install contacts no collective and publishes nothing",
        "# (docs/notes/2026-09-23-devin-newcomer-install-isolation.md). Turn these on",
        "# only for your own topology.",
        "[collective]",
        "enabled = false",
        "takeover = false",
        "",
        "[audit]",
        "enabled = false",
        "",
        "[review]",
        "enabled = false",
        "",
        "[kill]",
        "enabled = false",
        "",
    ]
    return "\n".join(lines)


def claude_mcp_argv(claude: str, *, repo_root: Path, workspace: Path,
                    config_path: Path, state_dir: Path, actor: str,
                    plain_server: bool = False) -> list[str]:
    """The `claude mcp add` argv - forward-slash paths throughout (Tower bug).

    New registrations get the stable launcher; plain_server is the explicit
    opt-out that preserves the old direct-server command.
    """
    module = "directive_queue_mcp.server" if plain_server else "directive_queue_mcp.launcher"
    return [claude, "mcp", "add", "--scope", "user", "directive-queue",
            "-e", f"DQ_ACTOR={actor}", "-e", f"WORKSPACE_ROOT={_fwd(workspace)}",
            "-e", f"AGENTFLOW_CONFIG={_fwd(config_path)}",
            "-e", f"DISPATCH_LOG_DIR={_fwd(state_dir / 'dispatch_logs')}",
            "--", _fwd(repo_root / ".venv" / "Scripts" / "python.exe"),
            "-m", module]


def devin_mcp_entry(*, repo_root: Path, workspace: Path, config_path: Path,
                    state_dir: Path, plain_server: bool = False) -> dict:
    """The mcpServers.directive-queue object for %APPDATA%/devin/mcp_config.json."""
    module = "directive_queue_mcp.server" if plain_server else "directive_queue_mcp.launcher"
    return {"command": _fwd(repo_root / ".venv" / "Scripts" / "python.exe"),
            "args": ["-m", module],
            "env": {"DQ_ACTOR": "devin", "WORKSPACE_ROOT": _fwd(workspace),
                    "AGENTFLOW_CONFIG": _fwd(config_path),
                    "DISPATCH_LOG_DIR": _fwd(state_dir / "dispatch_logs")}}


def write_devin_mcp(path: Path, entry: dict) -> None:
    """Merge the directive-queue entry into Devin's mcp_config.json."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = data["mcpServers"] = {}
    servers["directive-queue"] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _run_cmd(argv: list[str]) -> int:
    try:
        r = subprocess.run(argv, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except OSError as exc:
        print(f"    could not start {argv[0]}: {exc}")
        return 1
    for line in ((r.stdout or "") + (r.stderr or "")).splitlines():
        print(f"    {line}")
    return r.returncode


def _probe(argv: list[str], env: dict) -> str | None:
    return accounts.run_cli(argv, env)


def _register_task(settings, which: str) -> int:
    from agentflow_loop import install_task
    return install_task.main(settings, which)


def _doctor(settings) -> int:
    from agentflow_loop import doctor
    return doctor.main(settings)


BEAT_SETTINGS_TEMPLATE = Path("docs") / "templates" / "claude-settings-beat.json"


def beat_allowlist_rules(repo_root=None) -> list[str]:
    """The overseer beat's read-only permission rules - the template is the whole
    grant (docs/OVERSEER.md). Nothing that writes, merges, sends or sets."""
    path = Path(repo_root or REPO_ROOT) / BEAT_SETTINGS_TEMPLATE
    data = json.loads(path.read_text(encoding="utf-8"))
    return list(data["permissions"]["allow"])


def merge_beat_allowlist(path: Path, rules: list[str]) -> list[str]:
    """Append the missing rules to <path>'s permissions.allow; return those added.

    The file is created when absent. Entries already present stay where they sit;
    `deny` and every other key are never touched. A file that does not parse, or
    whose permissions/allow keys are the wrong shape, raises instead - merging
    blind would drop entries it could not read.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    perms = data.setdefault("permissions", {})
    if not isinstance(perms, dict):
        raise ValueError(f"{path}: permissions is not a JSON object")
    allow = perms.setdefault("allow", [])
    if not isinstance(allow, list):
        raise ValueError(f"{path}: permissions.allow is not a list")
    added = [rule for rule in rules if rule not in allow]
    if not added:
        return added                        # nothing to add - leave the file byte-identical
    allow += added
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return added


def apply_beat_allowlist(workspace, repo_root=None) -> int:
    """Merge the beat's read allowlist into <workspace>/.claude/settings.json and
    report what was added. Project scope only - the user-scope file is never
    touched (Beat_Read_Allowlist_Directive)."""
    path = Path(workspace) / ".claude" / "settings.json"
    try:
        rules = beat_allowlist_rules(repo_root)
    except (OSError, ValueError, KeyError) as exc:
        print(f"  beat allowlist: template unreadable ({exc}) - skipped")
        return 2
    try:
        added = merge_beat_allowlist(path, rules)
    except (OSError, ValueError) as exc:
        print(f"  beat allowlist: {path} unreadable ({exc}) - fix it, then retry")
        return 2
    if added:
        print(f"  beat allowlist: added {len(added)} read rule(s) to {path}:")
        for rule in added:
            print(f"    {rule}")
    else:
        print(f"  beat allowlist: all {len(rules)} read rules already in {path}")
    return 0


def run(*, ask=input, which=shutil.which, env=None, config_path=None,
        repo_root=None, run_cmd=None, register_task=None, probe=None,
        devin_default=None, doctor_fn=None, allowlist_only=False) -> int:
    """The wizard. Every machine touch is a seam: ask, which, env, run_cmd,
    register_task, probe and doctor_fn are all injectable for tests.
    `allowlist_only` is `--allowlist`: the 3.1 merge alone, no wizard."""
    env = dict(os.environ) if env is None else env
    repo_root = Path(repo_root or REPO_ROOT)
    run_cmd = run_cmd or _run_cmd
    probe = probe or _probe
    register_task = register_task or _register_task
    doctor_fn = doctor_fn or _doctor
    config_path = Path(config_path or env.get("AGENTFLOW_CONFIG")
                       or repo_root / "agentflow.toml")

    if allowlist_only:
        # `--allowlist`: only the allowlist merge (the directive's 3.1) - no
        # questions, no toml write, no registration. The workspace comes from
        # the existing toml; without one the overseer's own project dir
        # (REPO_ROOT.parent) is the settings scope the beat reads anyway.
        inst = _read_existing(config_path).get("install", {})
        workspace = inst.get("workspace") if isinstance(inst, dict) else None
        target = Path(os.path.expandvars(str(workspace))).expanduser() \
            if workspace else repo_root.parent
        if not workspace:
            print(f"  no [install] workspace in {config_path} - "
                  f"using {target} (the overseer's project dir)")
        return apply_beat_allowlist(target, repo_root)

    print(f"agentflow setup - writes {config_path}")
    print("safe to re-run: your existing answers become the defaults in brackets")
    existing = _read_existing(config_path)
    inst = existing.get("install", {})
    if not isinstance(inst, dict):
        inst = {}
    accounts_cfg = existing.get("accounts", {}) if isinstance(existing.get("accounts"), dict) else {}
    claude_cfg = accounts_cfg.get("claude", {}) if isinstance(accounts_cfg.get("claude"), dict) else {}
    devin_cfg = accounts_cfg.get("devin", {}) if isinstance(accounts_cfg.get("devin"), dict) else {}

    # The three questions. Everything else is detected.
    name = _ask(ask, "Install name (this machine's AgentFlow name)",
                inst.get("name") or _hostname())
    workspace = Path(os.path.expandvars(_ask(
        ask, "Workspace root (the folder your repos live in)",
        inst.get("workspace") or "~/Github"))).expanduser()
    owner = _ask(ask, "GitHub owner (your user or org)", inst.get("github_owner") or "")
    if not owner:
        print("a GitHub owner is required - it names your approver and queue actor")
        return 2
    state_dir = Path(os.path.expandvars(str(
        inst.get("state_dir") or _default_state_dir(env, name)))).expanduser()
    if state_dir == workspace or workspace in state_dir.parents \
            or state_dir == repo_root or repo_root in state_dir.parents:
        print(f"  state dir {state_dir} must sit outside the workspace and the checkout")
        print("  (config.load refuses it - pick another install name or edit the toml)")
        return 2
    print(f"  state dir: {state_dir} (outside every repo; edit the toml to move it)")

    # Detection, never questions.
    clis = detect_clis(which, devin_default)
    print("detected:")
    for cli, found in clis.items():
        print(f"    {cli}: {found or 'not found - ' + AGENT_HINTS[cli]}")
    keys = [k for k in KEY_VARS if env.get(k)]
    print(f"    model keys in env: {', '.join(keys) if keys else 'none'}")
    if env.get("ANTHROPIC_API_KEY"):
        print("    WARNING: ANTHROPIC_API_KEY is set - the claude CLI prefers it over")
        print("    a claude.ai login and bills that key's account. AgentFlow scrubs it")
        print("    from spawned runs; unset it for interactive use (docs/INSTALL.md).")

    auth_method = claude_cfg.get("auth_method") or "claude.ai"
    api_key_env = claude_cfg.get("api_key_env") or ""
    org_id = claude_cfg.get("org_id") or "unconfigured"
    team_id = devin_cfg.get("team_id") or "unconfigured"
    # Probe with the key that would mask a login removed - same scrub child_env does.
    probe_env = {k: v for k, v in env.items() if k != "ANTHROPIC_API_KEY"}
    if clis["claude"]:
        data = accounts.parse_claude_status(probe([clis["claude"], "auth", "status"], probe_env))
        if data and data.get("loggedIn"):
            auth_method = data.get("authMethod") or auth_method
            org_id = data.get("orgId") or org_id
        else:
            print("    claude found but not logged in - run `claude auth login`,")
            print("    then re-run `agentflow setup` to fill in the account")
    if clis["devin"]:
        team = accounts.parse_devin_status(probe([clis["devin"], "auth", "status"], probe_env)).get("Team ID")
        if team:
            team_id = team
        else:
            print("    devin found but not logged in - run `devin setup`,")
            print("    then re-run `agentflow setup` to fill in the account")

    secrets_file = state_dir / SECRETS_FILE
    key = _ask(ask, "Paste an OpenRouter or Groq key for free-model specialists (Enter to skip)")
    if key:
        var = _key_var(key)
        write_secret(secrets_file, var, key)
        _ensure_gitignored(state_dir)
        print(f"  saved {var} to {secrets_file} (outside the repo, gitignored)")

    approvers = existing.get("approvers", {})
    humans = approvers.get("humans") if isinstance(approvers, dict) else None
    approver = humans[0] if isinstance(humans, list) and humans else owner
    devin_off_path = clis["devin"] if clis["devin"] and not which("devin") else ""
    actor = f"{approver}-claude"
    delegate = ""
    if clis["claude"]:
        # Which shape the Claude session registers as decides whether it can mark
        # Done: the human name, or this install's overseer delegate (which needs
        # the [queue] opt-in written below). Re-runs default to the last answer.
        delegate_name = f"claude-{name}-overseer"
        queue_cfg = existing.get("queue", {}) if isinstance(existing.get("queue"), dict) else {}
        listed = queue_cfg.get("delegates") if isinstance(queue_cfg.get("delegates"), list) else []
        answer = _ask(ask, f"Register this session as {approver} at the keyboard ({actor}) "
                           f"or as an overseer delegate ({delegate_name})?",
                      delegate_name if delegate_name in listed else actor)
        if answer in (delegate_name, "delegate", "d"):
            actor = delegate = delegate_name
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if existing:
        config.backup(config_path)
        # The bak* overflow ring (hand-edit .bak-<label> files live outside
        # config.backup()'s five slots): quarantine everything past the newest
        # BACKUP_KEEP under state_dir, on the same write that grows the ring.
        config_backups.prune_backups(config_path.parent,
                                     quarantine_dir=state_dir / "config-backups")
    config_path.write_text(render_toml(
        name=name, workspace=workspace, state_dir=state_dir, owner=owner,
        approver=approver, secrets_file=secrets_file, auth_method=auth_method,
        org_id=org_id, team_id=team_id, api_key_env=api_key_env,
        devin_cli=devin_off_path, delegate=delegate), encoding="utf-8")
    print(f"wrote {config_path}")
    workspace.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    # The beat's read-only allowlist lands in the workspace's project-scope
    # Claude settings: the same six reads every beat then never waits on the
    # classifier (2026-09-28: two no-verdicts blinded a lean beat). Writes stay
    # behind the classifier by design.
    apply_beat_allowlist(workspace, repo_root)

    if clis["claude"]:
        if _yes(ask, "Register the directive-queue MCP server with Claude Code?"):
            argv = claude_mcp_argv(clis["claude"], repo_root=repo_root, workspace=workspace,
                                   config_path=config_path, state_dir=state_dir, actor=actor)
            if run_cmd(argv) == 0:
                print("    registered (restart Claude Code to pick it up)")
            else:
                print("    registration failed - re-run `agentflow setup`, or by hand:")
                print("    " + " ".join(argv))
    if clis["devin"]:
        if _yes(ask, "Register the directive-queue MCP server with the Devin CLI?"):
            mcp_cfg = Path(env.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "devin" / "mcp_config.json"
            write_devin_mcp(mcp_cfg, devin_mcp_entry(repo_root=repo_root, workspace=workspace,
                                                   config_path=config_path, state_dir=state_dir))
            print(f"    wrote directive-queue to {mcp_cfg} (restart Devin to pick it up)")

    try:
        settings = config.load(config_path)
    except config.ConfigError as exc:
        print(f"wrote {config_path} but it did not load: {exc}")
        return 2
    # The web portal is postponed in favor of the TUI (Robert, 2026-09-24:
    # docs/notes/2026-09-24-web-postponed-for-tui.md) - `agentflow watch` is the command
    # point; `agentflow install-task web` still registers it for anyone who wants it.
    print("  web: postponed - `agentflow watch` is the command point "
          "(`agentflow install-task web` if you want the browser portal)")
    # collective too: the status task is what makes this install visible to its
    # peers - an install that never registered it looks "not reachable" forever
    # (the 2026-09-28 cleanroom record). It fails closed when unconfigured.
    for task in ("pulse", "collective"):
        try:
            rc = register_task(settings, task)
        except Exception as exc:
            print(f"  {task}: registration raised {exc}")
            continue
        print(f"  {task}: " + ("scheduled task registered" if rc == 0
                              else f"not registered (code {rc}) - `agentflow install-task {task}` retries"))
    print("\nchecking the install (agentflow doctor):")
    return doctor_fn(settings)


if __name__ == "__main__":
    raise SystemExit(run(allowlist_only="--allowlist" in sys.argv[1:]))
