import os
import shutil
from pathlib import Path

from directive_queue_mcp import priority, queue_block

#: The checkout's own agentflow.toml - gitignored, never committed, so it IS
#: this install's identity. When nothing exported AGENTFLOW_CONFIG (the
#: scheduled tasks and the queue MCP server start with no env at all -
#: Install_Name_Env_Propagation, 2026-10-11) a process running from an
#: install's checkout still resolves that install. The same repo-local default
#: agentflow_loop.config.load(), mailbox_cli.resolve, setup.run and memory's
#: service_config already use; this package's readers were the only env-only
#: ones left.
REPO_CONFIG = Path(__file__).resolve().parents[3] / "agentflow.toml"


def _config_path(env: dict | None) -> str | Path | None:
    """The toml every AGENTFLOW_CONFIG reader below opens.

    A process-env read (env=None, or os.environ passed through) takes
    AGENTFLOW_CONFIG when the var is set, else REPO_CONFIG. A set var pointing
    at a missing file is never defaulted over - the isolation scrubs use
    exactly that to mean "no install", and the OSError branch then fails
    closed as before. An explicit env dict is authoritative: it answers only
    its own AGENTFLOW_CONFIG ({} means "no config"), which is how tests inject
    a hermetic env without the checkout's real toml leaking in.
    """
    if env is None or env is os.environ:
        return os.environ.get("AGENTFLOW_CONFIG") or REPO_CONFIG
    return env.get("AGENTFLOW_CONFIG")


def workspace_root(env: dict | None = None) -> Path:
    """The parent folder holding every repo: a non-empty WORKSPACE_ROOT env var, else
    [install].workspace from AGENTFLOW_CONFIG (expanded like _state_dir), else C:\\Github.
    Same read pattern as install_name(): an unreadable or keyless config falls through."""
    import tomllib
    env = os.environ if env is None else env
    if env.get("WORKSPACE_ROOT"):
        return Path(env["WORKSPACE_ROOT"])
    if cfg := _config_path(env):
        try:
            with open(cfg, "rb") as handle:
                install = tomllib.load(handle).get("install", {})
            if isinstance(install, dict) and install.get("workspace"):
                return Path(os.path.expandvars(os.path.expanduser(str(install["workspace"]))))
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return Path(r"C:\Github")


# Bound at import so every config.WORKSPACE_ROOT reader (and every test patch) keeps
# working; resources.py/server.py read it through the module at call time, never by value.
WORKSPACE_ROOT = workspace_root()

SERVER_NAME = os.getenv("MCP_SERVER_NAME", "DirectiveQueueMCP")


def _cli_from_agentflow_config(key: str, env: dict | None = None) -> str | None:
    """[cli].<key> from AGENTFLOW_CONFIG, or None — same read pattern as
    protected_repos()/install_name(). agentflow_loop.config already reads this
    section for its own headless calls (added because npm's claude.cmd shim
    breaks Windows CreateProcess — WinError 2/"system cannot find the file
    specified"); this package never read it, so a dispatch to claude-tower/
    claude-laptop resolved the same broken shim via shutil.which("claude")
    and died at spawn (found 2026-09-21, Tower_Audit_Board_Install_Directive).
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                value = tomllib.load(handle).get("cli", {}).get(key)
            if value:
                return value
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return None


def devin_cli_path(env: dict | None = None, which=None) -> str | None:
    """Where to find the local Devin CLI binary - used by runner.resolve_cli.
    Env var DEVIN_CLI_PATH wins, then the install's [cli] devin,
    then `devin` on PATH; None when none of them resolves.

    Read per call like install_name(): bound at import this held the real install's
    path for the whole process, so a test's env scrub could never reach it (the
    hermetic-suite leak found 2026-09-22). The last tier used to be a hardcoded path
    under one person's profile, which on any other machine produced a misleading
    "not found at C:\\Users\\<someone>\\..." (Devin_Cli_Fallback_Directive.md)."""
    env = os.environ if env is None else env
    which = which or shutil.which
    configured = env.get("DEVIN_CLI_PATH") or _cli_from_agentflow_config("devin", env)
    return configured or which("devin")


def antigravity_cli_path(env: dict | None = None, which=None) -> str | None:
    """Where to find the local Antigravity CLI binary (agy) - used by antigravity_run.py.
    Env var ANTIGRAVITY_CLI_PATH wins, then the install's [cli] antigravity, then `agy` on
    PATH; None when none of them resolves. Confirmed 2026-09-27: agy is not on PATH by
    default even when installed - the real binary sits under
    %LOCALAPPDATA%\\agy\\bin\\agy.exe, so a PATH-only lookup silently reports "not found"
    on an install where it works fine. Same per-call read as devin_cli_path/claude_cli."""
    env = os.environ if env is None else env
    which = which or shutil.which
    configured = env.get("ANTIGRAVITY_CLI_PATH") or _cli_from_agentflow_config("antigravity", env)
    return configured or which("agy")


def claude_cli(env: dict | None = None) -> str:
    """The claude CLI command — env DQ_CLAUDE_CLI, then the install's
    [cli] claude, then plain "claude" for a PATH lookup. Same per-call read
    as devin_cli_path(): the import-time CLAUDE_CLI constant resolved
    AGENTFLOW_CONFIG before conftest's scrub, so resolve_cli returned the real
    path and the test's mocked shutil.which never ran (2026-09-22, Tower)."""
    env = os.environ if env is None else env
    return env.get("DQ_CLAUDE_CLI", _cli_from_agentflow_config("claude", env) or "claude")


def _default_dispatch_log_dir(env: dict | None = None) -> Path:
    """Prefer the AgentFlow install's own state_dir/dispatch_logs — same read
    pattern as protected_repos()/install_name(). Falls back to a location inside
    this package's own tree (pre-AgentFlow / no config) so standalone use still
    works.

    Found 2026-09-21: every service.approve()/mark_done() call made directly
    (bypassing the `agentflow` CLI, which sets DISPATCH_LOG_DIR itself via
    os.environ.setdefault) fell back to the package-relative default instead of
    the state_dir one agentflow_budget/spend.py actually reads — 24 real
    dispatch records landed somewhere budget tracking never looked. Reading
    AGENTFLOW_CONFIG here directly closes that gap without a cross-package
    import (same as protected_repos()'s existing pattern).

    And 2026-10-11: the package-relative default is the caller the
    Install_Name_Env_Propagation directive traced the packages/queue state
    leak to. An env-less queue process resolved DISPATCH_LOG_DIR to
    <package>/dispatch_logs, so service._dispatch's `DISPATCH_LOG_DIR.parent`
    state_dir landed inside packages/queue — that is where the stray
    agents.jsonl, resource-live/ and resource-runs.jsonl came from. The
    _config_path() repo default resolves the real state_dir on any install,
    so the fallback only fires when no install exists at all.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                state_dir = tomllib.load(handle).get("install", {}).get("state_dir")
            if state_dir:
                return Path(os.path.expandvars(state_dir)).expanduser() / "dispatch_logs"
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return Path(__file__).resolve().parent.parent / "dispatch_logs"


# Dispatch logs live here — inside this package's own tree, NOT inside
# whatever repo gets dispatched to. A dispatched repo should stay
# exactly as clean as it was before dispatching; this workspace has
# already hit real confusion this session from untracked files
# accumulating in the wrong place.
DISPATCH_LOG_DIR = Path(
    os.getenv("DISPATCH_LOG_DIR", str(_default_dispatch_log_dir()))
)

# Repos that can never be dispatched to an agent, when an install lists them.
# Robert, 2026-10-12: no built-in floor - [repos].protected / DQ_PROTECTED_REPOS
# are an opt-in guard, and an install that names nothing protects nothing.
_FLOOR = frozenset()


def protected_repos(env: dict | None = None) -> frozenset[str]:
    """Env list, plus the AgentFlow install's [repos].protected - opt-in only; empty by default."""
    import tomllib
    env = os.environ if env is None else env
    names = {n.strip() for n in env.get("DQ_PROTECTED_REPOS", "").split(",") if n.strip()}
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                names |= set(tomllib.load(handle).get("repos", {}).get("protected", []))
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return frozenset(names) | _FLOOR


PROTECTED_REPOS = protected_repos()


# The account every personal repo's canonical copy lives under, unless a repo overrides it.
# Robert, 2026-09-25 21:55: "rfd62794 is canonical copy always for personal projects."
_CANONICAL_DEFAULT = "rfd62794"


def canonical_account(repo: str, env: dict | None = None) -> str | None:
    """The GitHub account (not a local remote name — accounts, not names, are what a
    canonical-remote check must compare, since installs name their remotes differently)
    that is canonical for `repo`. `_CANONICAL_DEFAULT` for every repo, UNLESS:

    - `[repos.canonical_overrides]` in AGENTFLOW_CONFIG maps `repo` to a different account
      (a team/external repo whose canonical copy is not rfd62794's) - overrides win outright.
    - the repo has no remote anywhere whose URL names ANY account at all that this function
      would recognize is handled by the CALLER (canonical_remote_name below), not here: this
      function always answers with a name (the default or the override); it is
      canonical_remote_name that returns None when the checkout has nothing matching it,
      which is what makes team/external repos with no rfd62794 remote a no-op (§4.6).
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                overrides = tomllib.load(handle).get("repos", {}).get("canonical_overrides", {})
            if isinstance(overrides, dict) and repo in overrides:
                return str(overrides[repo])
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return _CANONICAL_DEFAULT


def canonical_remote_name(repo_root: Path, repo: str, env: dict | None = None) -> str | None:
    """Memoized per bookkeeping pass (git_memo) when no env is passed; see
    _canonical_remote_name for the lookup itself."""
    if env is not None:
        return _canonical_remote_name(repo_root, repo, env)
    from directive_queue_mcp import git_memo
    return git_memo.get(("canonical", str(repo_root), repo),
                        lambda: _canonical_remote_name(repo_root, repo, None))


def _canonical_remote_name(repo_root: Path, repo: str, env: dict | None = None) -> str | None:
    """The LOCAL remote name on THIS checkout whose URL belongs to `canonical_account(repo)`
    - "origin" on the laptop (whose origin is rfd62794), something else on the Tower (whose
    origin is mirror-org) - or None when no configured remote matches at all, which is
    the correct, silent answer for:
      - a team/external repo that was never on the canonical account (item f) - nothing
        was misconfigured, there is simply nothing to check;
      - a repo where the checkout genuinely has no remote yet (a fresh worktree between
        `worktree add` and its first fetch).
    Reuses config._norm_remote_url's exact comparison (account match is a case-insensitive
    substring of the normalised URL's path — the same test rfd_publish.is_rfd_url already
    makes for "rfd62794", generalised to any configured account name). The `:` -> `/`
    normalisation covers scp-style SSH URLs (`git@github.com-personal:rfd62794/x.git`),
    where the account follows a colon, not a slash.
    """
    import subprocess
    account = canonical_account(repo, env).lower()
    no_window = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        listed = subprocess.run(["git", "-C", str(repo_root), "remote", "-v"],
                                capture_output=True, text=True, encoding="utf-8",
                                errors="replace", stdin=subprocess.DEVNULL,
                                creationflags=no_window, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in listed.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and f"/{account}/" in _norm_remote_url(parts[1]).replace(":", "/") + "/":
            return parts[0]
    return None


def publish_url(env: dict | None = None) -> str:
    """The install's `[publish] url` from AGENTFLOW_CONFIG - "" when unset, which is
    how the gated rfd62794 path reads as off (agentflow_loop.rfd_publish.publish_url).
    Same read pattern as protected_repos(): missing config is not an error, and this
    package reads the toml directly rather than importing agentflow_loop for it (same
    as _default_dispatch_log_dir)."""
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                return str(tomllib.load(handle).get("publish", {}).get("url") or "")
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return ""


def install_name(env: dict | None = None) -> str:
    """The install's [install].name — "" when no config resolves.

    Same read pattern as protected_repos(): the file comes from _config_path(),
    so a process-env read falls back to this checkout's own agentflow.toml when
    AGENTFLOW_CONFIG is unset. The old "deliberately no default" argument no
    longer holds: the fallback IS this install's own file, so an env-less
    scheduled task or queue MCP server resolves the install it runs on instead
    of reporting "unconfigured" (2026-10-11: every host-scoped row on tower-b
    went undispatchable to exactly that). Fail-closed is unchanged: a missing,
    unreadable or keyless file still returns "", and "" still never matches a
    host-scoped assignee check.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                return tomllib.load(handle).get("install", {}).get("name", "")
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return ""


INSTALL_NAME = install_name()


def exclude_repos(env: dict | None = None) -> tuple[str, ...] | None:
    """[install].exclude_repos - the Strict Pools denylist this install enforces.

    Same read pattern as install_name(): the toml is opened per call through
    _config_path, never imported from agentflow_loop. () when the key is
    absent - today's behaviour, nothing excluded; None when the key is present
    but is not a list of strings, the malformed case the guard fails closed
    on. A missing or unreadable file returns () like install_name()'s ""."""
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                value = tomllib.load(handle).get("install", {}).get("exclude_repos", [])
        except (OSError, tomllib.TOMLDecodeError):
            pass
        else:
            if not isinstance(value, list) \
                    or any(not isinstance(v, str) for v in value):
                return None
            return tuple(v.strip() for v in value)
    return ()


def budget_state_file(env: dict | None = None) -> Path | None:
    """<[install].state_dir>/budget.json from AGENTFLOW_CONFIG — the usage rows the
    queue-side `spent:` line (agent totals T6) sums. None when unconfigured; same read
    pattern as install_name(), and the same ~/%VAR% expansion agentflow_loop.config
    applies to state_dir."""
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if not cfg:
        return None
    try:
        with open(cfg, "rb") as handle:
            state_dir = tomllib.load(handle).get("install", {}).get("state_dir")
    except (OSError, tomllib.TOMLDecodeError):
        return None
    if not state_dir:
        return None
    return Path(os.path.expandvars(os.path.expanduser(str(state_dir)))) / "budget.json"


def usage_section(env: dict | None = None) -> dict:
    """AGENTFLOW_CONFIG's [usage] table ({} when unconfigured or unreadable) - read for
    `genai_prices` (agentflow_budget.genai_prices; on unless `genai_prices = false`)."""
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if not cfg:
        return {}
    try:
        with open(cfg, "rb") as handle:
            usage = tomllib.load(handle).get("usage", {})
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return dict(usage) if isinstance(usage, dict) else {}


def loop_state_file(env: dict | None = None) -> Path | None:
    """<[install].state_dir>/state.json from AGENTFLOW_CONFIG — the sustained CPU sample
    and other state the loop's resource gate writes. None when unconfigured; same read
    pattern as budget_state_file(), with the same ~/%VAR% expansion applied to state_dir."""
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if not cfg:
        return None
    try:
        with open(cfg, "rb") as handle:
            state_dir = tomllib.load(handle).get("install", {}).get("state_dir")
    except (OSError, tomllib.TOMLDecodeError):
        return None
    if not state_dir:
        return None
    return Path(os.path.expandvars(os.path.expanduser(str(state_dir)))) / "state.json"


def _state_dir(env: dict | None = None) -> Path | None:
    """<[install].state_dir> from AGENTFLOW_CONFIG, expanded; None when unconfigured
    or unreadable. Shared by dispatch_scratch_root() and dispatch_basetemp_root()."""
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if not cfg:
        return None
    try:
        with open(cfg, "rb") as handle:
            state_dir = tomllib.load(handle).get("install", {}).get("state_dir")
    except (OSError, tomllib.TOMLDecodeError):
        return None
    if not state_dir:
        return None
    return Path(os.path.expandvars(os.path.expanduser(str(state_dir))))


def dispatch_basetemp_root(env: dict | None = None) -> Path | None:
    """<[install].state_dir>/pt from AGENTFLOW_CONFIG — where a dispatched devin run's
    pytest basetemp lives, run-scoped, outside the worktree it can otherwise only write
    inside (Small_Fixes_3, found live on the Tower 2026-09-26: a basetemp left inside the
    checkout makes every AgentFlow fixture that builds an install.state_dir under it fail
    agentflow_loop.config.load's outside-the-checkout guard). None when unconfigured —
    callers fall back to the old in-worktree basetemp; same read pattern as
    budget_state_file()/loop_state_file().

    Named "pt", not "dispatch_scratch" (its pre-2026-09-26 name, see
    dispatch_scratch_root() below): that name plus the run slug and pytest's own nesting
    pushed the full basetemp past ~150 chars, so every dispatched full suite hit Windows
    MAX_PATH ("Filename too long" on the git-push fixtures) and the literal substring
    "scratch" in the path tripped test_tobor_prompt_has_neither_new_rule (seen on
    Decision_Telemetry and Smart_ID_Key). Short root + a 10-hex run-dir name keeps the
    whole basetemp under 60 chars beyond state_dir."""
    state_dir = _state_dir(env)
    return None if state_dir is None else state_dir / "pt"


def dispatch_scratch_root(env: dict | None = None) -> Path | None:
    """<[install].state_dir>/dispatch_scratch — the pre-2026-09-26 basetemp root, kept
    only so callers can prune its leftover run dirs; new runs use
    dispatch_basetemp_root() instead. None when unconfigured."""
    state_dir = _state_dir(env)
    return None if state_dir is None else state_dir / "dispatch_scratch"


def human_actor(base: str, env: dict | None = None) -> str:
    """The install-scoped form of a human actor name.

    Every install authenticates to the queue as the same literal actor
    (DQ_ACTOR=robert-claude on the tower, the laptop and cleanroom alike), so a
    status log entry alone cannot say which machine's session acted. This
    qualifies the actor by the install's [install].name through
    queue_block.INSTALL_SUFFIXES: "tower-b" -> "<base>-tower",
    "personal-laptop" -> "<base>-laptop", "cleanroom" -> "<base>-cleanroom" —
    the same short suffixes queue_block.HOST_SCOPED derives for
    claude-tower/devin-tower.

    Any other install name — "", unreadable config, or an install with no row
    in the table — returns base unchanged: never invent a suffix for an install
    we don't recognise, the same fail-safe spirit install_name()'s own docstring
    states for host-scoped assignees.
    """
    suffix = queue_block.INSTALL_SUFFIXES.get(install_name(env))
    return f"{base}-{suffix}" if suffix else base


def delegate_enabled(env: dict | None = None) -> bool:
    """Is this install's ``[queue] delegate = true`` in AGENTFLOW_CONFIG?

    The overseer delegate actors (delegate_actors() below) may approve queued
    work and carry Done on merged Review/Blocked work only when the install opts
    in here — Robert issues his stamp by writing that line AND registering an MCP
    server with DQ_ACTOR=<delegate name>. Same read pattern as install_name(): a
    missing or unreadable config is not an error, and every absent/malformed path
    returns False — the grant fails closed. Read per call, never cached at
    import, so deleting the line revokes on the next delegated call without a
    server restart.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                queue = tomllib.load(handle).get("queue", {})
                return isinstance(queue, dict) and queue.get("delegate") is True
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return False


def delegate_actors(env: dict | None = None) -> frozenset[str]:
    """queue_block.DELEGATE_ACTORS plus this install's ``[queue] delegates`` list.

    Lets each install name its own interactive overseer session (e.g.
    claude-cleanroom-overseer) as a delegate instead of the one built-in name
    (2026-09-28: five merged rows waited hours because cleanroom's overseer was
    not devin-overseer). Membership alone grants nothing: every delegated edge
    still needs delegate_enabled(). Same read pattern as delegate_enabled() -
    read per call, a missing/unreadable config or a non-list value yields just
    the built-in set. A name in HUMAN_ACTORS raises ValueError: config can never
    promote a delegate to human, and listing one is a mistake to surface.
    """
    import tomllib
    env = os.environ if env is None else env
    extra: set[str] = set()
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                queue = tomllib.load(handle).get("queue", {})
        except (OSError, tomllib.TOMLDecodeError):
            queue = {}
        names = queue.get("delegates") if isinstance(queue, dict) else None
        if isinstance(names, list):
            extra = {name.strip() for name in names if isinstance(name, str) and name.strip()}
    human = sorted(extra & queue_block.HUMAN_ACTORS)
    if human:
        raise ValueError(f"[queue] delegates lists human actor(s) {', '.join(human)}; "
                         "a delegate can never be a human - remove them from the list")
    return queue_block.DELEGATE_ACTORS | frozenset(extra)


#: The [delegate] section's complete schema - power config must parse exactly:
#: an unknown key is a typo that must refuse every delegated edge, never a
#: warn-and-ignore. The rules each key carries are enforced in service.py's
#: envelope seam; this parser only decides valid/absent/malformed.
_DELEGATE_KEYS = frozenset({
    "approve_bands", "exclude_repos", "respect_review_cap", "self_drafted",
    "approvals_per_hour", "cap_exempt_rows", "done_if_merged",
})


def _parse_delegate_envelope(env: dict | None = None) -> tuple[dict | None, str | None]:
    """(envelope, problem): the normalized [delegate] table, or None plus the
    malformed reason. (None, None) when the section is absent - not a problem,
    just no grant. Same per-call read pattern as delegate_enabled(): the queue
    package reads AGENTFLOW_CONFIG itself on every call so a config edit
    revokes without a restart, and every unreadable/malformed path fails
    closed - a malformed envelope is refused outright, never partially honored.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if not cfg:
        return None, None
    try:
        with open(cfg, "rb") as handle:
            raw = tomllib.load(handle).get("delegate")
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return None, f"cannot read {cfg}: {exc}"
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        return None, "[delegate] must be a table"
    unknown = sorted(set(raw) - _DELEGATE_KEYS)
    if unknown:
        return None, (f"unknown key(s) {', '.join(unknown)} in [delegate]; "
                      f"known keys are {', '.join(sorted(_DELEGATE_KEYS))}")
    bands = raw.get("approve_bands")
    if bands is not None:
        if not isinstance(bands, list) \
                or not all(type(b) is str for b in bands):
            return None, "approve_bands must be a list of band names"
        not_bands = [b for b in bands if b not in priority.BANDS]
        if not_bands:
            return None, (f"approve_bands entries {not_bands} are not priority bands "
                          f"({', '.join(priority.BANDS)})")
        if "urgent" in bands:
            return None, ('approve_bands may never name "urgent" - declaring '
                          "urgency is Robert's, so the envelope reads malformed")
    exclude = raw.get("exclude_repos", [])
    if not isinstance(exclude, list) or not all(type(r) is str for r in exclude):
        return None, "exclude_repos must be a list of repo names"
    respect_cap = raw.get("respect_review_cap", True)
    if type(respect_cap) is not bool:
        return None, "respect_review_cap must be a bool"
    self_drafted = raw.get("self_drafted", "allow")
    if self_drafted not in ("allow", "deny"):
        return None, 'self_drafted must be "allow" or "deny"'
    rate = raw.get("approvals_per_hour")
    if rate is not None and (type(rate) is not int or rate <= 0):
        return None, "approvals_per_hour must be a positive int, or absent"
    exempt = raw.get("cap_exempt_rows", [])
    # A glob-looking entry is dead config, not an error: matching is literal
    # "Repo/file.md" equality, so one can never match - and a filename with *,
    # ? or [ cannot exist anyway. Reported, never fatal to the envelope.
    if not isinstance(exempt, list) or not all(type(r) is str for r in exempt):
        return None, 'cap_exempt_rows must be a list of "Repo/file.md" strings'
    done_if_merged = raw.get("done_if_merged", False)
    if type(done_if_merged) is not bool:
        return None, "done_if_merged must be a bool"
    return {
        "approve_bands": list(bands) if bands is not None else None,
        "exclude_repos": list(exclude),
        "respect_review_cap": respect_cap,
        "self_drafted": self_drafted,
        "approvals_per_hour": rate,
        "cap_exempt_rows": list(exempt),
        "done_if_merged": done_if_merged,
    }, None


def delegate_envelope(env: dict | None = None) -> dict | None:
    """The install's [delegate] envelope from AGENTFLOW_CONFIG, normalized with
    defaults - or None when the section is absent, the file is
    unreadable/malformed, or any key is unknown or wrongly typed. [queue]
    delegate = true still answers "who is a delegate"; this answers "what a
    delegate may do", and both must be present before a delegated edge fires.
    """
    envelope, _problem = _parse_delegate_envelope(env)
    return envelope


def delegate_envelope_problem(env: dict | None = None) -> str | None:
    """Why delegate_envelope() returned None for a present-but-malformed
    [delegate] section - None when the section is absent (no problem) or
    valid. Lets a refusal name the typo'd key instead of guessing."""
    _envelope, problem = _parse_delegate_envelope(env)
    return problem


def done_path_fix(actor: str) -> str:
    """The one-sentence fix for a session refused at mark_done - shared by
    service.mark_done's refusal and the doctor's "can mark Done" row."""
    return (f"to mark Done from this session, register its directive-queue MCP with "
            f"DQ_ACTOR=robert-claude, or list {actor!r} under [queue] delegates with "
            f"delegate = true in agentflow.toml, or ask a robert-claude-* session")


def commit_status_enabled(env: dict | None = None) -> bool:
    """Is this install's ``[queue] commit_status = true`` in AGENTFLOW_CONFIG?

    When on, every queue status write commits the directive file it touched (on
    the queue's home branch: main/master, or the file's declared Base branch) so
    the bookkeeping stops piling up uncommitted and blocking
    auto-update's fast-forward. Same read pattern as delegate_enabled(): missing
    env/file/key or bad TOML all fail closed to False, read per call so deleting
    the line revokes on the next write.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                queue = tomllib.load(handle).get("queue", {})
                return isinstance(queue, dict) and queue.get("commit_status") is True
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return False


def ready_claim_enabled(env: dict | None = None) -> bool:
    """Is this install's ``[queue] ready_claim = true`` in AGENTFLOW_CONFIG?

    When on, `agentflow queue claim <repo> --next <branch>` claims the first
    row of the read-only `queue ready` view through the ordinary interactive
    claim, every check of which still runs (OSS_Queue_Ready_View_And_Atomic_Claim).
    Same fail-closed read as commit_status_enabled(): a missing env/file/key
    or bad TOML reads False, so --next is refused until an install opts in.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                queue = tomllib.load(handle).get("queue", {})
                return isinstance(queue, dict) and queue.get("ready_claim") is True
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return False


def rule_refresh_enabled(env: dict | None = None) -> bool:
    """Is this install's ``[queue] rule_refresh = true`` in AGENTFLOW_CONFIG?

    When on, a nudge/resume that re-uses a run's saved .devin.json re-checks
    the snapshot's rules against the live devin_rules.json and rewrites it
    when the live set adds an allow rule (the class-(d) stale snapshots of the
    2026-09-26 evidence review). Same fail-closed read pattern as
    commit_status_enabled(): missing env/file/key or bad TOML all read as
    False - the refresh is opt-in, never silently on.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                queue = tomllib.load(handle).get("queue", {})
                return isinstance(queue, dict) and queue.get("rule_refresh") is True
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return False


def rule_refresh_dry_run(env: dict | None = None) -> bool:
    """``[queue] rule_refresh_dry_run`` - defaults TRUE.

    With the refresh flag on and this unset or true, the seam only logs what a
    rewrite would add and writes nothing; an install turns the writes on with
    an explicit ``= false``. Anything but a literal TOML false reads as
    dry-run - a typo degrades to observing, never to silently rewriting a run's
    sandbox.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                queue = tomllib.load(handle).get("queue", {})
                return not (isinstance(queue, dict)
                            and queue.get("rule_refresh_dry_run") is False)
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return True


def _queue_int(key: str, env_name: str, default: int, env: dict | None = None) -> int:
    """A non-negative ``[queue]`` integer from AGENTFLOW_CONFIG, env-overridable.

    Same read pattern as delegate_enabled(): the env var wins when it parses to a
    non-negative int, then the config file's [queue] <key>, then the default —
    every absent or malformed path returns the default rather than raising. Read
    per call so a config edit applies without a restart.
    """
    import tomllib
    env = os.environ if env is None else env
    raw = env.get(env_name)
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = None
        if value is not None and value >= 0:
            return value
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                value = tomllib.load(handle).get("queue", {}).get(key)
            if type(value) is int and value >= 0:
                return value
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return default


def queue_max_depth(env: dict | None = None) -> int:
    """``[queue] max_depth`` — the deepest ``Depth`` a spawned child may have
    (sub-tasks spec S3/S5). Default 2; env override DQ_MAX_DEPTH."""
    return _queue_int("max_depth", "DQ_MAX_DEPTH", 2, env)


def queue_max_children(env: dict | None = None) -> int:
    """``[queue] max_children`` — the most children one parent may spawn
    (sub-tasks spec S5). Default 4; env override DQ_MAX_CHILDREN."""
    return _queue_int("max_children", "DQ_MAX_CHILDREN", 4, env)


def queue_max_subtasks_per_day(env: dict | None = None) -> int:
    """``[queue] max_subtasks_per_day`` — the most sub-task children the tick
    may auto-approve in a day, charged against the SAME daily counter propel's
    ``max_new_per_day`` spends (sub-tasks spec S8): one spawn budget per day,
    not two. Default 6; env override DQ_MAX_SUBTASKS_PER_DAY."""
    return _queue_int("max_subtasks_per_day", "DQ_MAX_SUBTASKS_PER_DAY", 6, env)


def queue_prefer(env: dict | None = None) -> tuple[str, ...]:
    """This install's ``[queue] prefer`` — repo names whose Approved devin
    directives this install should dispatch first when several compete
    (e.g. the tower prefers infra repos, the laptop docs/tests).

    Ordering only, never a boundary: host-scoped assignees are the hard rule.
    Same read pattern as delegate_enabled(): read per call, and every absent or
    malformed path returns () — no preference, strictly the queue's existing
    order. A single string is accepted as a one-name list.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                prefer = tomllib.load(handle).get("queue", {}).get("prefer", ())
        except (OSError, tomllib.TOMLDecodeError):
            return ()
        if isinstance(prefer, str):
            return (prefer,) if prefer else ()
        if isinstance(prefer, (list, tuple)):
            return tuple(str(r) for r in prefer if r)
    return ()


def push_timeout_s(repo_root: Path, env: dict | None = None) -> float | None:
    """The install's ``[queue.push_timeout_s].<repo folder name>`` — seconds a
    queue ``git push`` into this repo may take before the store kills the
    process tree, for a repo whose pre-push hook runs a real suite
    (Svc_Dashboard's ~130s, 2026-11-15: every status push died at the 15s
    default). None when unconfigured — PUSH_TIMEOUT then stands, so fast
    repos keep the stall detection.

    Keyed on the checkout's folder name, like [verify.recipes.<name>] and
    [queue.age_warn_hours]'s per-key overrides. Same read pattern as
    protected_repos(): the file comes from _config_path(), read per call so a
    toml edit applies without a restart; a missing/unreadable file, a
    non-table value, or a non-positive number all read as None — never a
    raise.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                table = tomllib.load(handle).get("queue", {}).get("push_timeout_s")
            if isinstance(table, dict):
                value = table.get(Path(repo_root).resolve().name)
                if isinstance(value, (int, float)) and not isinstance(value, bool) \
                        and value > 0:
                    return float(value)
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return None


def push_flush_repo_timeout_s(env: dict | None = None) -> int:
    """``[queue] push_flush_repo_timeout_s`` — wall-clock seconds one repo's
    pending-push flush attempt may take before the store kills that repo's
    git process tree and moves to the next pending repo (2026-12-06: a
    checkout stuck mid-rebase held the whole queue-push step's budget). One
    scalar for every repo — the per-repo override table is
    ``[queue.push_timeout_s]``'s job. Default 120; env override
    DQ_PUSH_FLUSH_REPO_TIMEOUT_S."""
    return _queue_int("push_flush_repo_timeout_s",
                      "DQ_PUSH_FLUSH_REPO_TIMEOUT_S", 120, env)


def queue_auto_approve_bands(env: dict | None = None) -> frozenset[str]:
    """This install's ``[queue] auto_approve_bands`` — the priority bands the
    tick's band auto-approve sweep may hand to ``service.approve``
    (Band_Auto_Approve_Directive).

    A comma-separated string (``"high"``, ``"high,urgent"``). The default when
    the key is absent, unreadable, or not a string is ``{"high"}`` — `urgent`
    stays a Robert-only stamp unless an install names it. An empty value
    disables the sweep on this install outright. Same read pattern as
    delegate_enabled(): read per call, so editing the toml takes effect on
    the next tick.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                value = tomllib.load(handle).get("queue", {}).get(
                    "auto_approve_bands", "high")
        except (OSError, tomllib.TOMLDecodeError):
            value = "high"
        if isinstance(value, str):
            return frozenset(b.strip().lower() for b in value.split(",") if b.strip())
    return frozenset({"high"})


def queue_auto_approve_rules(env: dict | None = None) -> tuple[str, ...]:
    """This install's ``[queue] auto_approve_rules`` — the approval_rules
    catalog names the tick's rule selector may hand to ``service.approve``
    (Auto_Approve_Rules_Directive).

    A TOML list of names (``["harness-small"]``); a comma-separated string is
    accepted like auto_approve_bands. Absent, empty, or malformed -> () and
    the rule selector does nothing: the catalog's defaults stay off. The
    names pass through lowercased but unvalidated - the catalog lives in
    agentflow_loop.approval_rules, which this package cannot import; the
    sweep drops unknown names and config.load() names them in the doctor
    ``config:`` warning. Same read pattern as queue_auto_approve_bands().
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                value = tomllib.load(handle).get("queue", {}).get(
                    "auto_approve_rules", ())
        except (OSError, tomllib.TOMLDecodeError):
            return ()
        if isinstance(value, str):
            value = value.split(",")
        if isinstance(value, (list, tuple)):
            return tuple(str(n).strip().lower() for n in value if str(n).strip())
    return ()


def queue_auto_approve_per_day(env: dict | None = None) -> int:
    """``[queue] auto_approve_per_day`` — the most rule-named approvals the
    tick's rule selector may land per local calendar day, counted in the
    install's auto_approve ledger. Default 4 (queue pacing, Robert's standing
    preference); 0 turns rule approvals off while leaving the band path
    alone, and a large value is the documented "no cap" setting. Env
    DQ_AUTO_APPROVE_PER_DAY. This sweep's cap only - the delegate envelope's
    hourly cap stays removed (Robert 2026-10-14)."""
    return _queue_int("auto_approve_per_day", "DQ_AUTO_APPROVE_PER_DAY", 4, env)


def _identity_int(key: str, env_name: str, default: int, env: dict | None = None) -> int:
    """A non-negative ``[identity]`` integer from AGENTFLOW_CONFIG, env-overridable.

    Same read pattern as _queue_int(): the env var wins when it parses, then the
    config's [identity] <key>, then the default — every absent or malformed path
    returns the default rather than raising. Read per call so a config edit applies
    without a restart.
    """
    import tomllib
    env = os.environ if env is None else env
    raw = env.get(env_name)
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = None
        if value is not None and value >= 0:
            return value
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                value = tomllib.load(handle).get("identity", {}).get(key)
            if type(value) is int and value >= 0:
                return value
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return default


def identity_rotate_days(env: dict | None = None) -> int:
    """``[identity] rotate_days`` — how old a signing key may get before doctor nags
    (Smart_ID_Key_Rotate: a signal for a later doctor finding, nothing rotates on a
    timer). Default 30; env override DQ_ROTATE_DAYS."""
    return _identity_int("rotate_days", "DQ_ROTATE_DAYS", 30, env)


def identity_overlap_days(env: dict | None = None) -> int:
    """``[identity] rotation_overlap_days`` — how long a retired signing key still
    verifies after `agentflow identity rotate`, while peers pull the new chain.
    Default 7, minimum 1; env override DQ_ROTATION_OVERLAP_DAYS."""
    return max(1, _identity_int("rotation_overlap_days", "DQ_ROTATION_OVERLAP_DAYS",
                                7, env))


def cheap_model(env: dict | None = None) -> str:
    """This install's ``[dispatch] cheap_model`` — the model slug a cheap-lane
    dispatch launches with (``devin --model <slug>``).

    "" when unset or unreadable: every dispatch is the strong lane and behaviour
    is unchanged. Read per call, like delegate_enabled(), so editing the toml
    takes effect on the next dispatch without a server restart.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                dispatch = tomllib.load(handle).get("dispatch", {})
            if isinstance(dispatch, dict):
                value = dispatch.get("cheap_model", "")
                return value if isinstance(value, str) else ""
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return ""


def default_model(env: dict | None = None) -> str:
    """This install's ``[dispatch] default_model`` — the model slug every devin
    dispatch launches with (``devin --model <slug>``) when neither the
    directive's `Model` row nor a policy lane named one.

    "" when unset or unreadable: every such dispatch is the strong lane (the
    CLI's account-default model) and behaviour is unchanged. Read per call,
    like cheap_model(), so editing the toml takes effect on the next dispatch
    without a server restart.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                dispatch = tomllib.load(handle).get("dispatch", {})
            if isinstance(dispatch, dict):
                value = dispatch.get("default_model", "")
                return value if isinstance(value, str) else ""
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return ""


def free_fallback_model(env: dict | None = None) -> str:
    """This install's ``[dispatch] free_fallback_model`` — the free slug a devin
    dispatch falls back to when its resolved model is paid and the devin
    budget pause holds the launch (service._dispatch's paid-default /
    free-fallback retry).

    "" when unset or unreadable: no fallback, the pause holds the dispatch as
    before. Read per call, like cheap_model(), so editing the toml takes
    effect on the next dispatch without a server restart.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                dispatch = tomllib.load(handle).get("dispatch", {})
            if isinstance(dispatch, dict):
                value = dispatch.get("free_fallback_model", "")
                return value if isinstance(value, str) else ""
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return ""


def _dispatch_block(env: dict | None = None) -> dict:
    """The ``[dispatch]`` table from AGENTFLOW_CONFIG, {} when unset/unreadable.
    Read per call, like cheap_model(), so editing the toml takes effect on the
    next dispatch without a server restart."""
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                dispatch = tomllib.load(handle).get("dispatch", {})
            if isinstance(dispatch, dict):
                return dispatch
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return {}


# --- Claude model lanes (Claude_Model_Lanes §3.1; docs/LANES.md) ---------------
#
# A `Model` row on a claude assignee names a lane (haiku|sonnet|opus|fable) or
# one of the slugs the table lists; `[dispatch.claude_lanes]` may repoint a
# lane's slug or add a lane alias. The lane NAME is what run records, swarm
# status and the daily report carry — the slug is only what `claude --model`
# launches with.
CLAUDE_LANES = {
    "haiku": "claude-haiku-4-5-20251001",
    "sonnet": "claude-sonnet-5",
    "opus": "claude-opus-5-5",
    "fable": "claude-fable-5-1",
}

# Weakest to strongest: a child's lane may sit at or below its parent's, never
# above (§3.4). opus/fable join the order only for that check — they are never
# a default: claude_default_lane() refuses them.
CLAUDE_LANE_RANK = {"haiku": 0, "sonnet": 1, "opus": 2, "fable": 3}

# A spawned claude child with no `Model` row takes its `Kind` row's lane (§3.2).
# Kinds absent here mean no lane default: "plan" wants an explicit opus/fable
# row, "build" stays on the devin/free lanes; an unknown kind is unmapped, not
# refused.
CLAUDE_KIND_LANES = {
    "inventory": "haiku",
    "verify": "haiku",
    "mechanical": "haiku",
    "merge": "haiku",
    # Routine steps (register PC-03): base resyncs and rebases, docs-only
    # edits, lint and size-limit fixes need no design judgment.
    "resync": "haiku",
    "rebase": "haiku",
    "docs": "haiku",
    "lint": "haiku",
    "size": "haiku",
    "review": "sonnet",
    "spec": "sonnet",
    "debug": "sonnet",
}


def claude_lanes(env: dict | None = None) -> dict[str, str]:
    """CLAUDE_LANES overlaid with ``[dispatch.claude_lanes]``: an install may
    repoint a lane's slug or add a lane alias; the name set a `Model` row can
    spell still starts from the table above."""
    lanes = dict(CLAUDE_LANES)
    extra = _dispatch_block(env).get("claude_lanes")
    if isinstance(extra, dict):
        for name, slug in extra.items():
            if name and slug:
                lanes[str(name).lower()] = str(slug)
    return lanes


def claude_lane_for(model: str | None, env: dict | None = None) -> str | None:
    """The lane name a `Model` row spells (an alias or a listed slug); None = not
    a claude lane. Case-insensitive like the devin catalog lookup."""
    value = str(model or "").lower()
    if not value:
        return None
    for name, slug in claude_lanes(env).items():
        if value == name or value == slug.lower():
            return name
    return None


def claude_slug_for(model: str | None, env: dict | None = None) -> str | None:
    """The slug ``claude --model`` receives for a lane name or listed slug."""
    lane = claude_lane_for(model, env)
    return claude_lanes(env).get(lane) if lane else None


def cheap_kinds(env: dict | None = None) -> frozenset[str]:
    """``[dispatch] cheap_kinds``: queue `Kind` values whose devin dispatches
    take the cheap lane when no `Model` row names a model (register PC-03).

    The install authorises the kinds, never the directive: a `Kind` row only
    names which entry to look up, as a `Policy` row does for backlog_policy.
    Empty (the default), unreadable, or no ``cheap_model``: nothing changes.
    """
    raw = _dispatch_block(env).get("cheap_kinds") or ()
    if not isinstance(raw, (list, tuple)):
        return frozenset()
    return frozenset(k.strip().lower() for k in raw if isinstance(k, str) and k.strip())


def claude_default_lane(env: dict | None = None) -> str:
    """``[dispatch] claude_default_lane``: the lane a claude dispatch with no
    `Model` row launches on. Default sonnet; opus and fable are refused even
    when configured — they require an explicit row (§3.1)."""
    lane = str(_dispatch_block(env).get("claude_default_lane") or "sonnet").lower()
    return lane if lane in ("haiku", "sonnet") else "sonnet"


def max_behind(env: dict | None = None) -> int:
    """This install's ``[dispatch] max_behind`` — how far behind its base a
    reused directive branch may be before the pre-dispatch stale gate
    (agentflow_loop.stale) Blocks the redispatch instead of reusing the branch.

    200 when unset or unreadable. Read per call, like cheap_model(), so editing
    the toml takes effect on the next dispatch without a server restart.
    """
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                dispatch = tomllib.load(handle).get("dispatch", {})
            if isinstance(dispatch, dict):
                value = dispatch.get("max_behind")
                if type(value) is int and value >= 0:
                    return value
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return 200


def prewarm_settings(env: dict | None = None) -> dict:
    """``[dispatch.prewarm]`` — the pre-warmed dispatch worktree pool
    (prewarm.py): parked, fully provisioned slots a first dispatch claims
    off the critical path.

    Defaults inert: enabled=false, one slot per repo (capped at 4), an
    explicit repos list (a slot costs a checkout plus a real .venv, so
    nothing is pooled by default), a 50-commit staleness bound that governs
    pool health only — claim still re-checkouts to the fresh base — and a
    10GB free-disk floor under which a build is skipped. Read per call via
    _dispatch_block like claude_lanes(), so an edit lands on the next tick.
    """
    out = {"enabled": False, "size": 1, "repos": [],
           "max_stale_commits": 50, "min_free_gb": 10}
    block = _dispatch_block(env).get("prewarm")
    if not isinstance(block, dict):
        return out
    out["enabled"] = bool(block.get("enabled", False))
    size = block.get("size")
    if type(size) is int and size >= 0:
        out["size"] = min(size, 4)
    repos = block.get("repos")
    if isinstance(repos, list):
        out["repos"] = [str(r) for r in repos if isinstance(r, str) and r]
    stale = block.get("max_stale_commits")
    if type(stale) is int and stale >= 0:
        out["max_stale_commits"] = stale
    floor = block.get("min_free_gb")
    if type(floor) in (int, float) and floor >= 0:
        out["min_free_gb"] = floor
    return out


def sandbox_settings(env: dict | None = None) -> tuple[list[str], list[str], int]:
    """(copy_roots, download_hosts, inbox_max_mb) from ``[sandbox]`` in
    AGENTFLOW_CONFIG — the Smart Safe File Copy / Download Access boundaries a
    directive's `Copy(...)`/`Download(...)` needs are vetted and staged against
    (docs/superpowers/specs/2026-09-24-safe-inbound-files.md, S2/S3).

    Defaults empty/empty/200: a missing table reads as no copy roots, no
    download hosts and the default cap — never an error, and fail-closed (an
    unconfigured install grants nothing). Read at call time, never cached, like
    load_devin_rules(): an edit to copy_roots applies to the very next approve.
    """
    import tomllib
    env = os.environ if env is None else env
    copy_roots: list[str] = []
    download_hosts: list[str] = []
    inbox_max_mb = 200
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                sandbox = tomllib.load(handle).get("sandbox", {})
        except (OSError, tomllib.TOMLDecodeError):
            sandbox = {}
        if isinstance(sandbox, dict):
            roots = sandbox.get("copy_roots")
            if isinstance(roots, list):
                copy_roots = [str(r) for r in roots if isinstance(r, str) and r]
            hosts = sandbox.get("download_hosts")
            if isinstance(hosts, list):
                download_hosts = [str(h) for h in hosts if isinstance(h, str) and h]
            cap = sandbox.get("inbox_max_mb")
            if type(cap) is int and cap >= 0:
                inbox_max_mb = cap
    return copy_roots, download_hosts, inbox_max_mb


def _state_dir(env: dict | None = None) -> Path | None:
    """``[install] state_dir`` from AGENTFLOW_CONFIG, or None when unconfigured."""
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if not cfg:
        return None
    try:
        with open(cfg, "rb") as handle:
            install = tomllib.load(handle).get("install", {})
    except (OSError, tomllib.TOMLDecodeError):
        return None
    state_dir = install.get("state_dir") if isinstance(install, dict) else None
    return Path(os.path.expandvars(state_dir)).expanduser() if state_dir else None


def model_slugs(env: dict | None = None) -> frozenset[str] | None:
    """Every slug ``devin --model`` accepts per the install's catalog snapshot
    (``<state_dir>/models/models_catalog.json``, written by ``agentflow models
    refresh``): variant ids, family ids and family aliases, lowercased.

    None when there is no readable snapshot - a `Model` row cannot be checked,
    so callers refuse it at write time and dispatch the strong lane. Read as
    plain JSON so the queue keeps no dependency on agentflow_models.
    """
    import json
    state_dir = _state_dir(env)
    if state_dir is None:
        return None
    try:
        data = json.loads((state_dir / "models" / "models_catalog.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    slugs: set[str] = set()
    for fam in data.get("families") or ():
        if not isinstance(fam, dict):
            continue
        slugs.update(str(v).lower() for v in (fam.get("id"), *(fam.get("aliases") or ())) if v)
        for var in fam.get("variants") or ():
            if isinstance(var, dict) and var.get("id"):
                slugs.add(str(var["id"]).lower())
    return frozenset(slugs)


def backlog_policy_path(env: dict | None = None) -> Path | None:
    """The install's backlog_policy.yaml: ``[install] backlog_policy`` when set,
    else ``<state_dir>/backlog_policy.yaml``. None when unconfigured — the cheap
    lane resolves policy entries from this file, and no resolvable path means
    the strong lane."""
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if not cfg:
        return None
    try:
        with open(cfg, "rb") as handle:
            install = tomllib.load(handle).get("install", {})
    except (OSError, tomllib.TOMLDecodeError):
        return None
    if not isinstance(install, dict):
        return None
    named = install.get("backlog_policy")
    if named:
        return Path(os.path.expandvars(named)).expanduser()
    state_dir = install.get("state_dir")
    if state_dir:
        return Path(os.path.expandvars(state_dir)).expanduser() / "backlog_policy.yaml"
    return None


def discovery_ignore(env: dict | None = None) -> tuple[str, ...]:
    """``[install] discovery_ignore`` from AGENTFLOW_CONFIG — extra workspace
    folder names scanner.is_scratch treats as scratch beyond its built-in
    shapes. Per-call like backlog_policy_path(): the value lands on the next
    scan, never cached at import."""
    import tomllib
    env = os.environ if env is None else env
    cfg = _config_path(env)
    if not cfg:
        return ()
    try:
        with open(cfg, "rb") as handle:
            names = tomllib.load(handle).get("install", {}).get("discovery_ignore", [])
    except (OSError, tomllib.TOMLDecodeError):
        return ()
    if not isinstance(names, (list, tuple)):
        return ()
    return tuple(str(n) for n in names if n)

# Dispatched code agents work in their own git worktree here, never in Robert's checkout.
# Dot-prefixed so the portfolio pulse and repo scans skip it.
WORKTREES_ROOT = Path(os.getenv("DQ_WORKTREES_ROOT", str(WORKSPACE_ROOT / ".worktrees")))

OPENCLAW_CLI = os.getenv("DQ_OPENCLAW_CLI", "openclaw")

# Spec §9 (2026-09-19): dispatched runs edit freely inside their own branch/worktree;
# Robert reviews before merge. Reverses ADR-002's "auto" — see ADR-003.
DEVIN_PERMISSION_MODE = os.getenv("DQ_DEVIN_PERMISSION_MODE", "accept-edits")
CLAUDE_PERMISSION_MODE = os.getenv("DQ_CLAUDE_PERMISSION_MODE", "acceptEdits")

# Shell commands a headless Claude run may use without a prompt nobody can answer.
CLAUDE_ALLOWED_TOOLS = tuple(
    os.getenv(
        "DQ_CLAUDE_ALLOWED_TOOLS",
        "Bash(git add:*)|Bash(git commit:*)|Bash(git status:*)|Bash(git diff:*)|Bash(git log:*)"
        "|Bash(git fetch:*)|Bash(git remote:*)|Bash(git rev-list:*)"
        "|Bash(uv run:*)|Bash(pytest:*)|Bash(python -m pytest:*)|Bash(cargo test:*)|Bash(cargo check:*)"
        "|Bash(npm test:*)|Bash(npx vitest:*)"
        "|mcp__directive-queue__get_directive_status|mcp__directive-queue__set_directive_status"
        "|mcp__directive-queue__create_directive|mcp__directive-queue__collective_relay",
    ).split("|")
)

# Robert's own user-level Devin config (permissions etc.) — a dispatched run
# layers deny rules on top of this via a per-run --config, never edits it.
DEVIN_RULES_FILE = Path(
    os.getenv("DQ_DEVIN_RULES", str(Path(__file__).resolve().parents[1] / "devin_rules.json"))
)


def load_devin_rules() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Read the dispatch permission rules AT DISPATCH TIME, not at import time.

    Why this exists: on 2026-09-20 a rule was committed at 21:54 and a dispatch at
    21:59 did not have it, because the MCP server imports this module once at startup
    and holds the constants in memory. Every rule change made during a running session
    was silently inert, and the failure looked like an agent misbehaving rather than a
    permission that never arrived.

    Falls back to the constants below when the file is missing or malformed, so a bad
    edit degrades to the vetted set rather than to no rules at all. A file that exists
    but parses to something unexpected is ignored for the same reason.
    """
    try:
        import json

        data = json.loads(DEVIN_RULES_FILE.read_text(encoding="utf-8"))
        allow = data.get("allow")
        deny = data.get("deny")
        if not isinstance(allow, list) or not isinstance(deny, list):
            return DEVIN_ALLOW_RULES, DEVIN_DENY_RULES
        if not all(isinstance(r, str) and r for r in allow + deny):
            return DEVIN_ALLOW_RULES, DEVIN_DENY_RULES
        return tuple(allow), tuple(deny)
    except (OSError, ValueError):
        return DEVIN_ALLOW_RULES, DEVIN_DENY_RULES


DEVIN_BASE_CONFIG = Path(os.getenv("DQ_DEVIN_BASE_CONFIG", str(Path(os.getenv("APPDATA", "")) / "devin" / "config.json")))

# A deny rule always wins over any allow (Devin CLI semantics). The deny set is
# organised by the boundary it protects; devin_rules.json carries the same tiers
# with the full rationale. This constant is the fallback for a missing/malformed
# rules file, so it must equal the file, not a narrower stale set.
#
# Every rule is a closed `Exec(<prefix>)` - an unclosed one is silently ignored
# by the CLI (2026-09-22 allow-side finding, same parser). That mattered: several
# denials were dead text where an allow prefix covered the command - `git branch
# -d` matched Exec(git branch), `git commit --amend` matched Exec(git commit),
# `git remote add` matched Exec(git remote), and `ls env:` matched Exec(ls).
# Closing them is what makes the tiers below real rather than aspirational.
#
# Tier a - deletion. rm is the actual deletion vector and killed a run holding a
# finished 558-line report on 2026-09-19. Cleanup is the harness's job, never
# the agent's. Remove- is broad on purpose: every Remove-* verb deletes something.
DEVIN_DENY_RULES = (
    "Exec(rm)",
    "Exec(Remove-)",
    "Exec(Remove-Item)",
    "Exec(del)",
    "Exec(erase)",
    "Exec(rd)",
    "Exec(rmdir)",
    "Exec(ri)",
    "Exec(Clear-Content)",
    "Exec(Clear-Item)",
    "Exec(git clean)",
    "Exec(git rm)",
    # Tier b - git publish/history. Only Robert integrates work.
    # `git config` is denied because it can set hooksPath -> arbitrary exec on the
    # next git operation, which routes around every other deny.
    # Push is the exception a run genuinely needs: a dispatch that cannot push
    # publishes nothing, and on 2026-09-22 three runs reported Review for work
    # that died with their worktrees. Deny wins over allow, so no global rule
    # can grant it safely - a blanket Exec(git push) deny kills the grant, and
    # an allow broad enough to work (Exec(git push origin directive/) admits
    # every directive push, refspecs and force forms included. The grant is
    # therefore a literal Exec(git push [-u] origin directive/<branch>) written
    # per run by runner.write_devin_config; the rules below keep every other
    # push shape refused - force/delete/flag forms, main/master/HEAD/refs
    # pushes, non-origin remotes, local-remote pushes and refspec deletions.
    # Publishing a work branch is publication (PR-reviewable), not integration.
    "Exec(git push --)",
    "Exec(git push -f)",
    "Exec(git push -d)",
    "Exec(git push .)",
    "Exec(git push -u .)",
    "Exec(git push upstream)",
    "Exec(git push -u upstream)",
    "Exec(git push origin main)",
    "Exec(git push origin master)",
    "Exec(git push -u origin main)",
    "Exec(git push -u origin master)",
    "Exec(git push origin HEAD)",
    "Exec(git push -u origin HEAD)",
    "Exec(git push origin refs)",
    "Exec(git push -u origin refs)",
    "Exec(git push origin :)",
    "Exec(git push -u origin :)",
    "Exec(git push origin -)",
    "Exec(git push -u origin -)",
    # Trailing space: an unclosed `Exec(git merge)` also prefix-matches `git merge-base`/
    # `git merge-tree`/`git merge-file` (real, read-only, non-mutating subcommands) under this
    # engine's plain command-prefix matching - the same closed-prefix discipline as `format `,
    # `sh `, `nc `, `sc `, `net `, `where ` below. 2026-09-26 evidence review: `git merge-base`
    # was refused 4-6x/wk for exactly this reason before it had its own allow rule.
    "Exec(git merge )",
    "Exec(git rebase)",
    "Exec(git reset)",
    "Exec(git checkout)",
    "Exec(git switch)",
    "Exec(git stash)",
    "Exec(git restore)",
    "Exec(git commit --amend)",
    "Exec(git branch -d)",
    "Exec(git branch -D)",
    "Exec(git branch -m)",
    "Exec(git branch -M)",
    "Exec(git branch -c)",
    "Exec(git branch -C)",
    "Exec(git branch -u)",
    "Exec(git branch -f)",
    "Exec(git branch -t)",
    "Exec(git branch --delete)",
    "Exec(git branch --move)",
    "Exec(git branch --copy)",
    "Exec(git branch --force)",
    "Exec(git branch --track)",
    "Exec(git branch --no-track)",
    "Exec(git branch --set-upstream)",
    "Exec(git branch --unset-upstream)",
    "Exec(git branch --edit-description)",
    "Exec(git remote add)",
    "Exec(git remote remove)",
    "Exec(git remote rm)",
    "Exec(git remote rename)",
    "Exec(git remote set-url)",
    "Exec(git remote set-head)",
    "Exec(git remote set-branches)",
    "Exec(git remote prune)",
    "Exec(git tag)",
    "Exec(git update-ref)",
    "Exec(git symbolic-ref)",
    "Exec(git reflog)",
    "Exec(git filter-branch)",
    "Exec(git filter-repo)",
    "Exec(git gc)",
    "Exec(git prune)",
    # worktree is denied per mutating subcommand, not as a family: `git worktree
    # list` is read-only and declarable through `## Sandbox needs` (test_sandbox
    # names it as the example of a legitimate narrow grant).
    "Exec(git worktree add)",
    "Exec(git worktree lock)",
    "Exec(git worktree move)",
    "Exec(git worktree prune)",
    "Exec(git worktree remove)",
    "Exec(git worktree repair)",
    "Exec(git worktree unlock)",
    "Exec(git config)",
    "Exec(git daemon)",
    "Exec(git instaweb)",
    "Exec(git send-email)",
    "Exec(git request-pull)",
    # Tier c - git flag bypass. Flags precede the subcommand, so
    # `git -C repo push` never matches a git push rule. This is also why git -C
    # can never be allowed: sibling-repo FILE reads go through Get-Content/cat.
    "Exec(git -C)",
    "Exec(git -c)",
    "Exec(git -P)",
    "Exec(git -p)",
    "Exec(git --git-dir)",
    "Exec(git --work-tree)",
    "Exec(git --exec-path)",
    "Exec(git --bare)",
    "Exec(git --no-pager)",
    "Exec(git --paginate)",
    # Tier d - exec bypass: cmdlets that exist to run scriptblocks and route
    # around every deny. Sort-Object/Group-Object are NOT denied - their
    # scriptblock -Property form is a residual accepted risk, same class as the
    # Exec(python) inherited from the base config.
    "Exec(ForEach-Object)",
    "Exec(foreach)",
    "Exec(Where-Object)",
    "Exec(Invoke-)",
    "Exec(iex)",
    "Exec(icm)",
    "Exec(Measure-Command)",
    "Exec(Start-)",
    "Exec(start)",
    "Exec(&)",
    "Exec(%)",
    "Exec(?)",
    "Exec(. )",
    # Tier e - shells/launchers/network egress. curl/wget can POST; the Fetch
    # tool exists for reads.
    "Exec(cmd)",
    "Exec(powershell)",
    "Exec(pwsh)",
    "Exec(bash)",
    "Exec(sh )",
    "Exec(wsl)",
    "Exec(ssh)",
    "Exec(scp)",
    "Exec(sftp)",
    "Exec(ftp)",
    "Exec(telnet)",
    "Exec(nc )",
    "Exec(ncat)",
    "Exec(curl)",
    "Exec(wget)",
    "Exec(iwr)",
    "Exec(irm)",
    "Exec(mshta)",
    "Exec(rundll32)",
    "Exec(regsvr32)",
    "Exec(wscript)",
    "Exec(cscript)",
    "Exec(msiexec)",
    # Tier f - process/system control. `reg` is also a prefix of Register-*, the
    # event-subscription cmdlets that execute scriptblocks - one deny covers both.
    "Exec(Stop-)",
    "Exec(kill)",
    "Exec(taskkill)",
    "Exec(tskill)",
    "Exec(Restart-)",
    "Exec(shutdown)",
    "Exec(logoff)",
    "Exec(tsdiscon)",
    "Exec(sc )",
    "Exec(schtasks)",
    "Exec(reg)",
    "Exec(icacls)",
    "Exec(cacls)",
    "Exec(takeown)",
    "Exec(attrib)",
    "Exec(cipher)",
    "Exec(diskpart)",
    # `format ` keeps its trailing space: bare `format` would also prefix-match
    # the allowed Format-* cmdlets. Format-Volume is the disk wipe hiding inside
    # that allowed family and gets its own rule.
    "Exec(format )",
    "Exec(Format-Volume)",
    "Exec(net )",
    "Exec(netsh)",
    "Exec(bcdedit)",
    "Exec(Set-ExecutionPolicy)",
    "Exec(Set-Item)",
    "Exec(Set-Acl)",
    "Exec(Set-Service)",
    "Exec(Set-MpPreference)",
    "Exec(Set-NetFirewallRule)",
    "Exec(Set-NetIP)",
    "Exec(Set-DnsClient)",
    "Exec(Set-AuthenticodeSignature)",
    "Exec(New-Service)",
    "Exec(New-ItemProperty)",
    "Exec(New-LocalUser)",
    "Exec(New-LocalGroup)",
    "Exec(New-PSDrive)",
    "Exec(New-ScheduledTask)",
    # Tier g - secret exfil: env-var printing forms that would land tokens in the
    # dispatch log. Needed because the broad read allows (Get-, ls, cat, dir,
    # type) would otherwise permit `Get-ChildItem env:`.
    "Exec($env)",
    "Exec($Env)",
    "Exec($ENV)",
    "Exec(env)",
    "Exec(printenv)",
    "Exec(Get-ChildItem env)",
    "Exec(Get-ChildItem Env)",
    "Exec(Get-Item env)",
    "Exec(Get-Item Env)",
    "Exec(Get-Content env)",
    "Exec(Get-Content Env)",
    "Exec(dir env)",
    "Exec(dir Env)",
    "Exec(ls env)",
    "Exec(ls Env)",
    "Exec(cat env)",
    "Exec(cat Env)",
    "Exec(type env)",
    "Exec(type Env)",
    "Exec(gci env)",
    "Exec(gci Env)",
    "Exec(gc env)",
    "Exec(gc Env)",
    "Exec(cmdkey)",
    "Exec(vaultcmd)",
)

# A dispatched Devin run still needs to report its own status back, and must be able to
# look around without a confirmation prompt (headless runs end on the first refused command;
# SyncBus Phase 1 died on `cat .gitignore && find ... | head`).
# WHAT THIS LIST IS, AND WHAT IT IS NOT.
#
# It is not a sandbox and must not be relied on as one. The base config already
# grants interpreters, and an agent that can write files into its worktree and
# run python has arbitrary code execution by construction. Narrowing every rule
# to a safe prefix would mean forbidding the tooling the work requires.
#
# What the list actually does is prevent casual footguns and force deliberate action:
# an agent cannot wander into a destructive command, and a rule it needs but lacks
# stops the run loudly instead of doing something unintended quietly.
#
# The real boundary is elsewhere, and it is what should be trusted:
#   - every run happens in an isolated git worktree on its own directive branch
#   - the only push a run can make is its own directive branch (a literal per-run
#     grant from runner.write_devin_config); merge, rebase, reset and checkout
#     are denied, so nothing reaches main
#   - rm and Remove-* are denied, so casual deletion needs a different binary
#   - only Robert merges and only Robert marks work Done
#
# Rules match by COMMAND PREFIX with no argument inspection. So a broad prefix grants
# everything beneath it: `Exec(uv)` would grant `uv pip install <anything>`. Prefer the
# narrowest prefix that does the job, and never assume a deny rule constrains a command
# reached through another binary.
#
# 2026-09-25: read-only execs granted permanently (Robert) after three
# RFD_Memory_MCP dispatches died running read-only commands against the live repo
# path outside the worktree. The allow list is organised in tiers; whole cmdlet
# families that only read (Get-*, Test-*, Select-*, Format-*, Write-*, Convert*,
# Join-/Split-*) are granted by family prefix, with narrow single rules wherever a
# family hides a mutating member.
DEVIN_ALLOW_RULES = (
    # Tier 1 - queue MCP tools: the run's only channel back.
    "mcp__directive-queue__get_directive_status",
    "mcp__directive-queue__list_directives",
    "mcp__directive-queue__set_directive_status",
    # The sub-task spawn verb (spec S5): a run expands its directive's
    # `## Sub-tasks` checklist by creating Queued children under itself.
    # Bounded by the live-parent rule and the max_depth/max_children caps.
    "mcp__directive-queue__create_directive",
    # The collective fast-path relay (collective-fastpath spec): a run may run a
    # chat command on a peer install's router, stamped as "devin" - the peer's own
    # router refusals still apply, so the relay transports, never grants.
    "mcp__directive-queue__collective_relay",
    # Tier 2 - read-only inspection: whole families that only read.
    # Get-ChildItem/Get-Content also stay as literals - the test pins them so the
    # core readers survive any future narrowing of the Get- family prefix.
    "Exec(Get-ChildItem)",
    "Exec(Get-Content)",
    "Exec(Get-)",
    "Exec(Test-)",
    "Exec(Select-)",
    "Exec(Compare-)",
    "Exec(Group-)",
    "Exec(Format-)",
    "Exec(Write-)",
    "Exec(ConvertTo-)",
    "Exec(ConvertFrom-)",
    "Exec(Join-)",
    "Exec(Split-)",
    "Exec(Measure-Object)",
    "Exec(Sort-Object)",
    "Exec(Out-String)",
    "Exec(Set-Location)",
    "Exec(Push-Location)",
    "Exec(Pop-Location)",
    "Exec(cd)",
    "Exec(pushd)",
    "Exec(popd)",
    "Exec(ls)",
    "Exec(dir)",
    "Exec(cat)",
    "Exec(type)",
    "Exec(head)",
    "Exec(tail)",
    "Exec(wc)",
    "Exec(grep)",
    "Exec(findstr)",
    # `-n` only: suppresses auto-print, the read-only sed shape a run reaches for to
    # show a line range (2026-09-26, Tower forensics: `sed -n "25,37p" levels.py` had
    # no rule at all, so even the non-chained form was refused).
    "Exec(sed -n)",
    "Exec(sort)",
    "Exec(uniq)",
    "Exec(diff)",
    "Exec(comm)",
    "Exec(where )",
    "Exec(file)",
    "Exec(stat)",
    "Exec(readlink)",
    # `-n` only: a pure boolean predicate (is this env var non-empty?) with zero
    # side effects regardless of argument - it never prints the value, so it is
    # not a tier-g secret-exfil risk. 2 refusals/wk (2026-09-26 evidence review):
    # a run checking an optional key was configured before using it.
    "Exec(test -n)",
    "Exec(more)",
    "Exec(echo)",
    "Exec(printf)",
    "Exec(whoami)",
    "Exec(hostname)",
    "Exec(netstat)",
    "Exec(systeminfo)",
    # tasklist is read-only process inspection - diagnosing a stuck run needs it,
    # and it must not be confused with taskkill, which stays denied below.
    "Exec(tasklist)",
    # sqlite3 enforces read-only at the engine level - DB forensics (memory.db).
    "Exec(sqlite3 -readonly)",
    # Tier 3 - git read. `find` has no safe prefix (`find -delete`); git ls-files
    # is the lister that cannot delete. flag-first git forms are denied above.
    "Exec(git status)",
    "Exec(git diff)",
    "Exec(git log)",
    "Exec(git show)",
    "Exec(git branch)",
    "Exec(git rev-parse)",
    "Exec(git remote)",
    "Exec(git fetch)",
    "Exec(git rev-list)",
    "Exec(git ls-files)",
    "Exec(git ls-remote)",
    "Exec(git blame)",
    "Exec(git describe)",
    "Exec(git shortlog)",
    "Exec(git show-ref)",
    "Exec(git for-each-ref)",
    # Read-only diagnostics that happen to start with the string "git merge"/
    # "git count" but are not the denied `git merge`/mutating commands - token-wise
    # prefix matching (sandbox.py's own model of this engine's semantics) already
    # treats `git merge-base` as distinct from the `Exec(git merge)` deny.
    # 4 refusals/wk each (2026-09-26 evidence review): a run computing a common
    # ancestor before deciding how to proceed, or sizing the object store.
    "Exec(git merge-base)",
    "Exec(git count-objects)",
    "Exec(git --version)",
    "Exec(git help)",
    # Tier 4 - git work: add/commit, Robert-approved 2026-09-21 after dispatches
    # finished their work and died at `git commit`, which no rule allowed.
    # `git push` has no entry here on purpose: the only allowed push is the run's
    # own directive/* branch, granted as a literal per-run rule by
    # runner.write_devin_config - a global rule cannot scope that safely
    # (deny wins over allow; see DEVIN_DENY_RULES tier b).
    "Exec(git add)",
    # 2026-09-22: three runs died on commands their own directive told them to use.
    # mkdir was the worst - a directive that says "move files into scripts/debug"
    # cannot be completed without it. Creating a directory is not a deletion vector.
    "Exec(git commit)",
    "Exec(mkdir)",
    "Exec(New-Item)",
    "Exec(uv run python --version)",
    "Exec(uv run --no-sync python --version)",
    "Exec(python --version)",
    # Version probes (2026-09-24, laptop): runs died asking to confirm `node --version`
    # during discovery; exact version forms only, never a bare interpreter prefix.
    "Exec(node --version)",
    "Exec(npm --version)",
    "Exec(npx --version)",
    "Exec(uv --version)",
    # Same self-probe class as the interpreter version probes above: harmless,
    # no side effects. 2 refusals/wk (2026-09-26 evidence review).
    "Exec(devin --help)",
    "Exec(git check-ignore)",
    # Tier 5 - the repo's own build/test runner: code the repo already vets.
    # `uv run python -c` stays NOT grantable (arbitrary code) - checks go in a
    # committed pytest file. `npm run ` runs only scripts the repo declares.
    # Read-only agentflow commands so overseer beats can poll the workspace
    # without dying on a tool-confirmation rejection (2026-09-22).
    "Exec(uv run agentflow decisions)",
    "Exec(uv run agentflow news)",
    "Exec(uv run agentflow status)",
    # The mailbox is every run's default channel (docs/notes/2026-09-24-mailbox-agent-default.md):
    # read and send only - `mailbox serve` (hosting a hub) stays ungranted.
    "Exec(uv run agentflow mailbox read)",
    "Exec(uv run agentflow mailbox send)",
    "Exec(uv run pytest)",
    "Exec(uv run --extra dev python -m pytest)",
    # A repo whose test extra just runs pytest directly, no `python -m` - narrow
    # (pytest baked into the prefix, nothing else reachable through it).
    # 35 refusals/wk, the single largest missing-rule shape (2026-09-26 evidence
    # review): RFD_IT_Services_Site/Portfolio-shaped repos died on their own
    # declared test command.
    "Exec(uv run --extra dev pytest)",
    # Portfolio's declared suite command (backlog_policy quality.checks): it has no
    # project venv, so its runner is `uv run --no-project ...`. Without this rule every
    # dispatched Portfolio run died at its own verification step (2026-09-22).
    "Exec(uv run --no-project --python 3.12 --with pytest --with pyyaml pytest)",
    "Exec(uv run python -m pytest)",
    "Exec(uv run ruff)",
    "Exec(uv run mypy)",
    "Exec(uv run flake8)",
    "Exec(uv run black)",
    "Exec(npm run build)",
    "Exec(npm run )",
    "Exec(npm test)",
    "Exec(npm ci)",
    "Exec(npx vitest run)",
    "Exec(npx vitest)",
    "Exec(npx tsc)",
    "Exec(npx eslint)",
    "Exec(npx prettier)",
    "Exec(cargo test)",
    "Exec(cargo check)",
    "Exec(dotnet build)",
    "Exec(dotnet test)",
    "Exec(go test)",
    "Exec(go vet)",
    # RFDGameStudio/RFD_IT_Services_Site's static-site build runner - the repo's
    # own declared build command, same class as `npm run build`/`cargo test`
    # above. Both the relative and bare forms because Windows working-directory
    # convention varies by repo. 5 refusals/wk combined (2026-09-26 evidence
    # review).
    "Exec(./hugo.exe --config)",
    "Exec(hugo.exe --config)",
    "Exec(pre-commit run)",
    # 2026-09-23 (Robert, narrow scope): emulator-backed Firestore rules test
    # verification. `emulators:exec "<cmd>"` is the one-shot headless-safe
    # form; bare `emulators:start` is deliberately NOT granted (blocks
    # forever, same footgun class as `npm test`'s watch mode). `firebase
    # deploy`/`firebase login` remain ungranted on purpose.
    "Exec(firebase emulators:exec)",
    "Exec(firebase --version)",
    # Tier 6 - scoped external. Robert's explicit approval 2026-09-20, repo
    # creation only; `gh repo create --push` performs its own push internally,
    # so it is not caught by the push denies - which is the point.
    "Exec(gh repo create)",
)


#: The read-only role rules (reviewer, verifier, summarizer, research -
#: Devin_All_Pipeline_Roles_Directive): what a review/summary/research headless
#: `devin -p` run may do. Everything the builder set grants that mutates -
#: set_directive_status/create_directive/collective_relay, git add/commit, the
#: per-run push grant, mkdir/New-Item, the test/build runners - is ABSENT here:
#: an unlisted command needs a confirmation a headless run cannot give, which
#: is itself a refusal. The verdict goes out over stdout (the fenced-json
#: contract); the lane stores it, so a review run never writes queue state.
READONLY_ALLOW_RULES = (
    # Tier 1 - queue MCP reads only.
    "mcp__directive-queue__get_directive_status",
    "mcp__directive-queue__list_directives",
    # Tier 2 - read-only inspection families (same as the builder set).
    "Exec(Get-ChildItem)",
    "Exec(Get-Content)",
    "Exec(Get-)",
    "Exec(Test-)",
    "Exec(Select-)",
    "Exec(Compare-)",
    "Exec(Group-)",
    "Exec(Format-)",
    "Exec(Write-)",
    "Exec(ConvertTo-)",
    "Exec(ConvertFrom-)",
    "Exec(Join-)",
    "Exec(Split-)",
    "Exec(Measure-Object)",
    "Exec(Sort-Object)",
    "Exec(Out-String)",
    "Exec(Set-Location)",
    "Exec(Push-Location)",
    "Exec(Pop-Location)",
    "Exec(cd)",
    "Exec(pushd)",
    "Exec(popd)",
    "Exec(ls)",
    "Exec(dir)",
    "Exec(cat)",
    "Exec(type)",
    "Exec(head)",
    "Exec(tail)",
    "Exec(wc)",
    "Exec(grep)",
    "Exec(findstr)",
    "Exec(sed -n)",
    "Exec(sort)",
    "Exec(uniq)",
    "Exec(diff)",
    "Exec(comm)",
    "Exec(where )",
    "Exec(file)",
    "Exec(stat)",
    "Exec(readlink)",
    "Exec(test -n)",
    "Exec(more)",
    "Exec(echo)",
    "Exec(printf)",
    # Tier 3 - git read, whole family. `git fetch` stays: a review compares
    # against remote refs. `Exec(git branch)` allows `git branch <name>` -
    # a stray local ref, denied by the closed `git branch ` extra deny below.
    "Exec(git status)",
    "Exec(git diff)",
    "Exec(git log)",
    "Exec(git show)",
    "Exec(git branch)",
    "Exec(git rev-parse)",
    "Exec(git remote)",
    "Exec(git fetch)",
    "Exec(git rev-list)",
    "Exec(git ls-files)",
    "Exec(git ls-remote)",
    "Exec(git blame)",
    "Exec(git describe)",
    "Exec(git shortlog)",
    "Exec(git show-ref)",
    "Exec(git for-each-ref)",
    "Exec(git merge-base)",
    "Exec(git count-objects)",
    "Exec(git check-ignore)",
    "Exec(git --version)",
    "Exec(git help)",
    # Read-only agentflow surface (same grants the builder set carries for
    # beats): poll the workspace, read the mailbox. `queue set`, `merge`,
    # `dispatch`, `claim` and `done*` are denied below.
    "Exec(uv run agentflow decisions)",
    "Exec(uv run agentflow news)",
    "Exec(uv run agentflow status)",
    "Exec(uv run agentflow mailbox read)",
)


#: Extra denies a read-only role's config carries on top of DEVIN_DENY_RULES.
#: Most of these need no deny to stay refused (they are simply absent from
#: READONLY_ALLOW_RULES); the explicit entries exist so the boundary is
#: declarative and so a future allow-list addition cannot silently re-open a
#: write path. `git add`/`git commit` were the builder tier-4 grants; a bare
#: `git push` had no deny at all (only flag/ref shapes did); `git branch `
#: (trailing space) closes the create-a-branch form the read allow grants.
READONLY_EXTRA_DENY_RULES = (
    "Exec(git add)",
    "Exec(git commit)",
    "Exec(git push)",
    "Exec(git apply)",
    "Exec(git cherry-pick)",
    "Exec(git revert)",
    "Exec(git branch )",
    "Exec(mkdir)",
    "Exec(New-Item)",
    "Exec(Set-Content)",
    "Exec(Add-Content)",
    "Exec(Out-File)",
    "Exec(Copy-Item)",
    "Exec(Move-Item)",
    "Exec(Rename-Item)",
    # The guarded interactive surfaces: merge/queue writes/done/dispatch are
    # an interactive session's, never a headless review run's.
    "Exec(uv run agentflow merge)",
    "Exec(uv run agentflow queue)",
    "Exec(uv run agentflow done)",
    "Exec(uv run agentflow claim)",
    "Exec(uv run agentflow dispatch)",
)


def _norm_remote_url(url: str) -> str:
    """Comparable form of a remote URL or path: no userinfo, no trailing / or .git."""
    import re
    url = re.sub(r"^(https?://)[^/@]+@", r"\1", str(url).strip().replace("\\", "/"))
    url = url.rstrip("/")
    return (url[:-4] if url.endswith(".git") else url).lower()


def remotes_to_check(repo_root: Path, env: dict | None = None) -> list[str]:
    """Memoized per bookkeeping pass (git_memo) when no env is passed; the
    list is copied so a caller cannot edit the cached one."""
    if env is not None:
        return _remotes_to_check(repo_root, env)
    from directive_queue_mcp import git_memo
    return list(git_memo.get(("remotes", str(repo_root)),
                             lambda: _remotes_to_check(repo_root, None)))


def _remotes_to_check(repo_root: Path, env: dict | None = None) -> list[str]:
    """Remote names whose view of a branch counts: "origin" first, always, then every local
    remote whose URL is configured in [collective].publish_remotes or [pulse].push_remotes
    (a URL string or a {url = ..., gh_user = ...} table). A configured URL the checkout has
    no remote for is skipped - only remotes the checkout can actually fetch are reported.

    The installs publish to different remotes (the 2026-09-23 split-visibility and
    stale-mirror notes); the claim check already votes across remotes, and the Review and
    Done checks ask these (Multi_Remote_Checks_Directive.md).
    """
    import subprocess
    import tomllib
    env = os.environ if env is None else env
    wanted: set[str] = set()
    cfg = _config_path(env)
    if cfg:
        try:
            with open(cfg, "rb") as handle:
                data = tomllib.load(handle)
        except (OSError, ValueError):
            data = {}
        for section, key in (("collective", "publish_remotes"), ("pulse", "push_remotes")):
            for entry in (data.get(section, {}) or {}).get(key, []) or []:
                url = entry.get("url") if isinstance(entry, dict) else entry
                if url:
                    wanted.add(_norm_remote_url(url))
    out = ["origin"]
    if not wanted:
        return out
    no_window = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        listed = subprocess.run(["git", "-C", str(repo_root), "remote", "-v"], capture_output=True,
                                text=True, encoding="utf-8", errors="replace",
                                stdin=subprocess.DEVNULL, creationflags=no_window, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return out
    for line in listed.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] not in out and _norm_remote_url(parts[1]) in wanted:
            out.append(parts[0])
    return out
