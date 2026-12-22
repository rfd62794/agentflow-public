"""
The `## Sandbox needs` section of a directive: declared per-run command grants.

RULES.md asks every directive that needs commands beyond devin_rules.json to
declare them; this module is what reads the declaration. A directive lists its
extra needs as bullets under a `## Sandbox needs` heading, each entry a rule in
devin_rules.json vocabulary — `Exec(<prefix>)`, `Read(<absolute path>)`, or
`mcp__<server>__<tool>`. `Read(...)` is one exception to "devin_rules.json
vocabulary": there is no global Read grant to extend, so a directive declares
its own extra read root (a tool's own overflow/scratch directory, a sibling
checkout) and validate() refuses one that is a whole drive or the user's
profile root. `Write(...)` is never accepted from a declaration — the only
write grant is the run's own worktree, set by write_devin_config, never widened
by a directive.
`Copy(<absolute path>)` and `Download(<https url>)` are the other exceptions —
not permission grants at all, but declared inbound files the harness itself
stages into the run's worktree inbox (.agentflow/inbox/) before launch: a Copy
path must sit under a configured [sandbox] copy_roots entry and a Download
URL's host must be in download_hosts (spec
docs/superpowers/specs/2026-09-24-safe-inbound-files.md, S2/S3).
Exec grants are literal prefixes: `*` is not a wildcard. A trailing ` *`
(`Exec(uv run agentflow models *)`, written to mean "any subcommand") is
already what the prefix means, so parse_needs folds it into the prefix; an
`*` anywhere else in an Exec rule is reported as malformed.
service._dispatch validates the list and merges the granted subset into that
run's per-dispatch devin config: a scoped grant that dies with the run instead
of a global allowlist rule that outlives its reason.

parse_needs is pure text in, lists out — no I/O, same discipline as
queue_block.py. validate reads the allow/deny rules at dispatch time through
config.load_devin_rules, so a rules-file edit applies to the very next dispatch.
"""

from __future__ import annotations

import os
import re
import urllib.parse
from typing import NamedTuple

from directive_queue_mcp import config, queue_block

_NEEDS_HEADING_RE = re.compile(r"^##\s+sandbox\s+needs\s*$", re.IGNORECASE)
# The section ends at the next h1/h2 heading; ### subsections stay inside it.
_SECTION_END_RE = re.compile(r"^#{1,2}(?:\s|$)")
_BULLET_RE = re.compile(r"^\s*[-*+]\s+(?P<body>.*?)\s*$")
_EXEC_RE = re.compile(r"^Exec\((?P<prefix>.*)\)$", re.DOTALL)
# `Read(<absolute path>)` - a directive's own declared extra read root (e.g. a
# tool's own scratch/overflow directory outside the worktree). Never `Write`:
# a declared need may only ever widen what a run can READ, never what it can
# write - that grant is worktree()-only and is never something a directive asks for.
_READ_RE = re.compile(r"^Read\((?P<path>.*)\)$", re.DOTALL)
# `Copy(<absolute path>)` / `Download(<https url>)` - declared inbound files the
# harness stages into the worktree's .agentflow/inbox/ at dispatch (spec S2/S3).
# Never Write: like Read these widen what a run can reach IN, never what
# anything can write to outside the worktree.
_COPY_RE = re.compile(r"^Copy\((?P<target>.*)\)$", re.DOTALL)
_DOWNLOAD_RE = re.compile(r"^Download\((?P<url>.*)\)$", re.DOTALL)
# A fenced code block is example text, never live section content — a directive
# that *shows* a `## Sandbox needs` section inside ``` fences declares nothing.
_FENCE_RE = re.compile(r"^\s*```")
# A non-bullet line that still looks like a rule (missing its `- ` marker) is
# malformed, not invisible — the author meant it to be parsed.
_LIKE_RULE_RE = re.compile(r"^(exec\s*\(|mcp__|copy\s*\(|download\s*\()", re.IGNORECASE)
# "none"/"n/a"/"no-op" is a clean declaration of no needs, not a malformed rule.
_NONE_RE = re.compile(r"^(none|nothing|n/?a|no[ -]?op)\b", re.IGNORECASE)
_TRAILING_STAR_RE = re.compile(r"^Exec\((?P<prefix>.*?)\s+\*\)$", re.DOTALL)
# `permission_mode: <mode>` is a policy declaration (Dispatch_Permission_Policy),
# not a permission rule — permission_policy reads it; it is never an Exec grant.
_MODE_DECL_RE = re.compile(r"^permission_mode\s*:", re.IGNORECASE)


class Needs(NamedTuple):
    """What a `## Sandbox needs` section declared."""
    rules: list[str]
    malformed: list[str]


def _is_rule(entry: str) -> bool:
    """One entry in devin_rules.json vocabulary: Exec(<prefix>), Read(<path>),
    Copy(<path>), Download(<url>), or mcp__<server>__<tool>."""
    exec_match = _EXEC_RE.match(entry)
    if exec_match is not None:
        return bool(exec_match.group("prefix").strip())
    read_match = _READ_RE.match(entry)
    if read_match is not None:
        return bool(read_match.group("path").strip())
    copy_match = _COPY_RE.match(entry)
    if copy_match is not None:
        return bool(copy_match.group("target").strip())
    download_match = _DOWNLOAD_RE.match(entry)
    if download_match is not None:
        return bool(download_match.group("url").strip())
    if entry.startswith("mcp__") and " " not in entry:
        server, sep, tool = entry[len("mcp__"):].partition("__")
        return bool(sep) and bool(server.strip("_")) and bool(tool.strip("_"))
    return False


def _fold_trailing_star(entry: str) -> str:
    """`Exec(uv run agentflow models *)` -> `Exec(uv run agentflow models)`.

    Devin's Exec rules are literal prefixes; the `*` an author writes for "any
    subcommand" is already what a prefix means, so fold it rather than ship a rule
    that matches nothing (Model_Inventory, 2026-09-23, refused twice on exactly this).
    """
    match = _TRAILING_STAR_RE.match(entry)
    return f"Exec({match.group('prefix')})" if match else entry


def parse_needs(text: str) -> Needs:
    """Extract the bullet list under a `## Sandbox needs` heading.

    The heading match is case-insensitive and the section ends at the next h1/h2
    heading. A directive with no such section yields empty lists — absence is
    never an error. Bullets whose content is not a rule in devin_rules.json
    vocabulary land in `malformed` so the caller can report them instead of the
    section silently granting less — or more — than the author wrote. Lines
    inside a fenced code block are example text and are never parsed; a
    non-bullet line that still looks like a rule, and a bullet that is neither
    a rule nor an explicit "none" declaration, are reported as malformed.
    """
    rules: list[str] = []
    malformed: list[str] = []
    in_section = False
    in_fence = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not in_section:
            if _NEEDS_HEADING_RE.match(line.strip()):
                in_section = True
            continue
        if _SECTION_END_RE.match(line):
            break
        bullet = _BULLET_RE.match(line)
        if bullet is None:
            if _LIKE_RULE_RE.match(line.strip()):
                malformed.append(line.strip())
            continue
        body = _fold_trailing_star(bullet.group("body").strip("`").strip())
        if _NONE_RE.match(body) and not _is_rule(body):
            continue
        if _MODE_DECL_RE.match(body):
            continue
        if _is_rule(body):
            # A `*` surviving the fold is not a wildcard Devin honors — report
            # the entry rather than grant a prefix that matches nothing.
            if _EXEC_RE.match(body) and "*" in body:
                malformed.append(body)
            else:
                rules.append(body)
        else:
            malformed.append(body or line.strip())
    return Needs(rules, malformed)


# A single-token prefix grants everything beneath the binary, and for these
# that is arbitrary code execution or worse by construction — devin_rules.json's
# own _comment names the class: Exec(uv) grants `uv pip install <anything>`,
# Exec(find) grants `find . -delete`. git is in the same class (`git clean -fd`,
# `git rm` reach deletion the Exec(rm) deny names through a different binary).
_INTERPRETERS = frozenset({
    "python", "python3", "py", "node", "deno", "bun", "perl", "ruby", "php",
    "sh", "bash", "zsh", "fish", "powershell", "pwsh", "cmd",
})
_PACKAGE_MANAGERS = frozenset({
    "uv", "uvx", "pip", "pip3", "pipx", "npm", "npx", "yarn", "pnpm", "cargo",
})
# First tokens that must never be granted as a bare single-word prefix — a
# `Exec(<name>)` rule hands over the whole binary: interpreters, package
# managers, shells/launchers, network egress, deletion, process/system
# control, and secret-printing forms (ported from the declaration branch).
_NEVER_FIRST = frozenset({
    "python", "python3", "py", "node", "deno", "bun", "ruby", "perl", "php",
    "java", "rscript", "julia",
    "pip", "pip3", "pipx", "uvx", "conda", "poetry", "npm", "npx", "yarn",
    "pnpm", "bunx", "gem", "composer", "choco", "winget", "apt", "apt-get",
    "brew", "scoop",
    "find", "fd", "locate",
    "sh", "bash", "zsh", "fish", "cmd", "powershell", "pwsh", "wsl",
    "cscript", "wscript", "mshta", "rundll32", "regsvr32", "msiexec",
    "bitsadmin", "sudo", "runas", "psexec",
    "ssh", "scp", "sftp", "ftp", "telnet", "nc", "ncat", "curl", "wget",
    "iwr", "irm", "invoke-webrequest", "invoke-restmethod",
    "rm", "del", "erase", "rd", "rmdir", "ri",
    "kill", "taskkill", "tskill", "shutdown", "logoff", "sc", "schtasks",
    "reg", "regedit", "icacls", "cacls", "takeown", "attrib", "cipher",
    "diskpart", "format", "net", "netsh", "bcdedit", "sfc", "dism",
    "env", "printenv", "cmdkey", "vaultcmd", "$env",
    "iex", "icm", "foreach", "&", ".", "%", "?",
})
_BARE_UNSAFE = _INTERPRETERS | _PACKAGE_MANAGERS | {"find", "git", "sudo"} | _NEVER_FIRST

# `uv <sub>` forms that reach package installation or interpreter management —
# the same capability a bare Exec(uv) grants, spelled narrowly.
_UV_MUTATING_SUBS = frozenset({
    "pip", "add", "remove", "sync", "tool", "venv", "init", "publish",
    "python", "self", "lock", "build", "cache", "export", "tree",
})

# PowerShell mutating-verb families — a first token starting with any of these
# reaches mutation whatever the rest of the command is.
_NEVER_FAMILY = (
    "invoke-", "start-", "stop-", "restart-", "remove-", "clear-",
    "register-", "measure-", "foreach-object", "where-object",
    "set-executionpolicy", "set-item", "set-acl", "set-service",
    "set-mppreference", "set-net", "set-dns", "set-authenticodesignature",
    "set-content", "set-variable",
    "new-service", "new-itemproperty", "new-local", "new-psdrive",
    "new-scheduledtask", "new-object", "new-selfsignedcertificate",
    "format-volume", "out-file", "add-content",
)
# Git prefix families a declaration may never open — history rewrite, ref
# manipulation, remote/worktree mutation. `list`-style read verbs stay
# declarable; the check is token-wise like the deny-rule match.
_NEVER_PREFIXES = (
    "git clean", "git rm", "git stash", "git restore", "git commit --amend",
    "git tag", "git update-ref", "git symbolic-ref", "git reflog",
    "git filter-branch", "git filter-repo", "git gc", "git prune",
    "git config", "git daemon", "git instaweb", "git send-email",
    "git request-pull", "git branch -",
    "git remote add", "git remote remove", "git remote rm",
    "git remote rename", "git remote set", "git remote prune",
    "git worktree add", "git worktree remove", "git worktree move",
    "git worktree prune", "git worktree lock", "git worktree unlock",
    "git worktree repair",
)
# Toolchains whose named subcommands publish, install, or mutate the
# environment — `cargo publish`, `go install`, `dotnet nuget push`, ...
_TOOLCHAIN_MUTATING = {
    "cargo": {"install", "uninstall", "add", "remove", "update", "publish",
              "login", "owner", "yank", "clean"},
    "go": {"install", "get", "mod", "generate", "clean", "work"},
    "dotnet": {"tool", "add", "remove", "nuget", "restore", "publish",
               "workload", "package"},
}

# A merge is never a declared need either. `agentflow merge` is gated to
# interactive and delegated actors by merge_identity's AGENTFLOW_DISPATCHED
# refusal, `gh pr merge` and `agentflow merge-ready` are the same authority a
# level down, and the local `git merge` deny in devin_rules.json covers the
# raw form. A directive naming any of them in `## Sandbox needs` asks for the
# one grant no dispatched run may hold - refused outright, so the pin lives in
# the validator, not in a missing allow entry one edit could add back.
_NEVER_MERGE = (
    ("gh", "pr", "merge"),
    ("agentflow", "merge"),
    ("agentflow", "merge-ready"),
    ("uv", "run", "agentflow", "merge"),
    ("uv", "run", "agentflow", "merge-ready"),
)

# `uv run` flags that consume the following token as their value; without this
# `uv run --extra dev python -c` hides the interpreter behind the flag value.
_UV_RUN_VALUE_FLAGS = frozenset({
    "-p", "--python", "--extra", "--with", "--group", "--directory",
    "--project", "--index", "--index-url", "--default-index", "--find-links",
    "--requirements", "--constraints", "--overrides", "--env-file",
    "--config-file", "--cache-dir", "--python-preference", "--exclude-newer",
})

# `uv run` flags that fetch — an interpreter, a package, an index, or a refresh.
# Any of them in a declared `uv run` need reaches the network/install path.
_UV_RUN_FETCH_FLAGS = frozenset({
    "--with", "--with-requirements", "--python", "-p",
    "--index-url", "--extra-index-url", "--find-links",
    "--refresh", "--upgrade",
})

# `python -m <these>` is package/environment mutation, not "run a module".
_PIP_LIKE_MODULES = frozenset({"pip", "ensurepip", "venv"})


def _is_prefix(shorter: list[str], longer: list[str]) -> bool:
    return len(shorter) <= len(longer) and shorter == longer[: len(shorter)]


def _is_interpreter_exec(tokens: list[str]) -> bool:
    """Do these tokens hand an interpreter arbitrary code?

    `python -c ...`, `python -m` with no module, `python -m pip`, and any other
    flag form are all exec/mutation paths. A named script (`python deploy.py`)
    or a named module (`python -m pytest`) is a contained grant — the same
    shape the global rules already allow.
    """
    if tokens[0] not in _INTERPRETERS:
        return False
    if len(tokens) == 1:
        return True
    second = tokens[1]
    if second == "-c" or (tokens[0] == "cmd" and second.startswith("/")):
        return True
    if second == "-m":
        return len(tokens) < 3 or tokens[2] in _PIP_LIKE_MODULES
    return second.startswith("-")


def _uv_run_grants_python_dash_c(tokens: list[str]) -> bool:
    """Is a `uv run ...` prefix still open enough to reach `python -c`?"""
    rest = tokens[2:]
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        flag = rest[i]
        i += 1
        if flag in _UV_RUN_VALUE_FLAGS and "=" not in flag and i < len(rest):
            i += 1
    tail = rest[i:]
    return not tail or _is_interpreter_exec(tail)


def _exec_inner(rule: str) -> str | None:
    """The command inside an `Exec(<command>)` rule, None for other rule forms."""
    match = _EXEC_RE.match(rule)
    return match.group("prefix") if match is not None else None


def copy_target(rule: str) -> str | None:
    """The path inside a `Copy(<path>)` rule, stripped; None for other forms."""
    match = _COPY_RE.match(rule)
    return match.group("target").strip().strip('"') if match is not None else None


def download_url(rule: str) -> str | None:
    """The URL inside a `Download(<url>)` rule, stripped; None for other forms."""
    match = _DOWNLOAD_RE.match(rule)
    return match.group("url").strip() if match is not None else None


def _covered_by_allow(rule: str, allow) -> bool:
    """Is this rule already granted by the global allow list?

    Covered means the rule equals an existing allow entry, or its `Exec(...)`
    command starts with an existing allow entry's command — the same
    case-insensitive command-prefix matching the CLI itself applies, so the
    declaration grants nothing the run would not already have.
    """
    inner = _exec_inner(rule)
    inner_lower = inner.lower() if inner is not None else None
    for entry in allow:
        if rule.lower() == entry.lower():
            return True
        entry_inner = _exec_inner(entry)
        if (inner_lower is not None and entry_inner
                and inner_lower.startswith(entry_inner.lower())):
            return True
    return False


def _read_root_too_broad(path: str) -> str | None:
    """None when `path` is narrow enough to grant as a declared Read() root; else
    what it would open up.

    A whole drive or the user's own profile root reach far more than any
    legitimate declared need (a tool's own overflow/scratch directory, a sibling
    repo checkout) - refuse those outright rather than trust the directive's
    author to have scoped it narrowly.
    """
    normalized = path.strip().strip('"').rstrip("\\/")
    if not normalized:
        return "an empty path"
    if re.fullmatch(r"[A-Za-z]:", normalized) or normalized in ("", "\\", "/"):
        return "a whole drive"
    profile = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    if normalized.lower() == str(profile).rstrip("\\/").lower():
        return "the user profile root"
    return None


def _under_copy_root(path: str, root: str) -> bool:
    """`path` equals `root` or is nested under it — separators normalized and
    case-folded so a Downloads path compares equal however it was written (the
    same prefix-containment test _is_prefix does for tokens, on path parts)."""
    candidate = path.replace("/", "\\").rstrip("\\").lower()
    base = root.strip().strip('"').replace("/", "\\").rstrip("\\").lower()
    return bool(base) and (candidate == base or candidate.startswith(base + "\\"))


def _copy_problem(rule: str, target: str, copy_roots) -> str | None:
    """One refusal reason for a Copy() path, or None when it is grantable.

    The path must be a plain absolute path: `..` segments and a bare drive or
    UNC root with nothing under it are refused outright; anything else must be
    equal to, or nested under, one of the install's `[sandbox] copy_roots`
    entries (spec S2 — declared, not discovered).
    """
    raw = target.strip().strip('"')
    parts = [p for p in re.split(r"[\\/]+", raw) if p and p != "."]
    if ".." in parts:
        return f"{rule} contains '..' - a Copy() path must be a plain absolute path"
    normalized = raw.replace("/", "\\").rstrip("\\")
    if not normalized or re.fullmatch(r"[A-Za-z]:", normalized):
        return f"{rule} names a bare drive root with nothing under it"
    if normalized.startswith("\\\\") \
            and len([p for p in normalized.split("\\") if p]) <= 2:
        return f"{rule} names a bare UNC root with nothing under it"
    if not any(_under_copy_root(normalized, root) for root in copy_roots):
        return f"{rule} is not under a configured copy_roots entry"
    return None


def _download_problem(url: str, download_hosts) -> str | None:
    """One refusal reason for a Download() URL, or None when it is grantable:
    https only, and the host an exact member of download_hosts — never a suffix
    match (`github.com` must not also grant `evilgithub.com.example`). Staging
    reuses this to re-vet every redirect hop it is offered."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return f"Download({url}) is not a parseable URL"
    if parts.scheme.lower() != "https":
        return f"Download({url}) is not an https URL"
    host = parts.hostname
    if not host or host.lower() not in {h.strip().lower() for h in download_hosts}:
        return f"Download({url})'s host is not in a configured download_hosts entry"
    return None


def _check_rule(rule: str, deny_exec: list[list[str]], deny_other: list[str],
                allow, copy_roots, download_hosts) -> str | None:
    """One rejection reason for a declared rule, or None when it is grantable."""
    read_match = _READ_RE.match(rule)
    if read_match is not None:
        path = read_match.group("path").strip()
        if not path:
            return f"{rule!r} has an empty Read() path"
        if rule.lower() in deny_other:
            return f"{rule} matches a deny rule"
        too_broad = _read_root_too_broad(path)
        if too_broad:
            return f"{rule} grants {too_broad} as a Read root"
        return None
    copy_match = _COPY_RE.match(rule)
    if copy_match is not None:
        target = copy_match.group("target").strip()
        if not target:
            return f"{rule!r} has an empty Copy() path"
        if rule.lower() in deny_other:
            return f"{rule} matches a deny rule"
        return _copy_problem(rule, target, copy_roots)
    download_match = _DOWNLOAD_RE.match(rule)
    if download_match is not None:
        url = download_match.group("url").strip()
        if not url:
            return f"{rule!r} has an empty Download() URL"
        if rule.lower() in deny_other:
            return f"{rule} matches a deny rule"
        return _download_problem(url, download_hosts)
    exec_match = _EXEC_RE.match(rule)
    if exec_match is None:
        if _is_rule(rule):
            if rule.lower() in deny_other:
                return f"{rule} matches a deny rule"
            return None
        return f"{rule!r} is not a rule in devin_rules.json vocabulary"
    # A rule the global allow list already grants is accepted as-is, full stop:
    # declaring it adds nothing the run would not already have, and the deny
    # rules still win at exec time (deny always beats allow downstream).
    if _covered_by_allow(rule, allow):
        return None
    tokens = [t.lower() for t in exec_match.group("prefix").split()]
    if not tokens:
        return f"{rule!r} has an empty Exec() prefix"
    for deny in deny_exec:
        # A rule matches a deny entry when its prefix either names a denied
        # command directly (`git push origin` under `git push`) or opens a space
        # that contains one (`git` granting `git push`). Token-wise, not
        # string-wise: `git merge-base` is not `git merge`.
        if _is_prefix(tokens, deny) or _is_prefix(deny, tokens):
            return f"{rule} matches deny rule Exec({' '.join(deny)})"
    # Push can never arrive through a declared need. The push denies are
    # deliberately disjoint from directive/* - that is where the per-run grant
    # lives - so Exec(git push origin directive/) matches none of them, yet
    # write_devin_config appends vetted needs verbatim and the entry would
    # prefix-grant a push of EVERY directive branch (review, 2026-09-23).
    # runner._push_grant is the only push source.
    if tokens[:2] == ["git", "push"]:
        return (f"{rule} asks for git push - push rights come only from the "
                "per-run branch grant, never from a declared need")
    # Git's global options move the subcommand out of token 2, so every deny
    # keyed on `git <subcommand>` misses them: `git --git-dir=.git push ...`
    # matched nothing and was granted (review round 2, 2026-09-23). A need
    # never has a reason to reach git through a global option.
    if tokens[0] == "git" and len(tokens) > 1 and tokens[1].startswith("-"):
        return (f"{rule} passes a git global option ({tokens[1]}) - declare the "
                "plain `git <subcommand>` form instead")
    for never in _NEVER_PREFIXES:
        # Same token-wise shape as the deny_exec loop: refused when the rule
        # names the prefix directly or opens a space containing it.
        prefix = never.split()
        if _is_prefix(tokens, prefix) or _is_prefix(prefix, tokens):
            return f"{rule} reaches the never-grantable `{never}` family"
    for never in _NEVER_MERGE:
        # Same bidirectional token match: `Exec(uv run agentflow merge)` names
        # it, `Exec(agentflow)` or `Exec(uv run agentflow)` opens the space
        # containing it - a merge is never a declared need.
        if _is_prefix(list(never), tokens) or _is_prefix(tokens, list(never)):
            return (f"{rule} asks for a merge - merging is never a declared "
                    "need for a dispatched run")
    if any(tokens[0].startswith(fam) for fam in _NEVER_FAMILY):
        return f"{rule} grants the mutating family {tokens[0]}"
    if len(tokens) == 1 and tokens[0] in _BARE_UNSAFE:
        return f"{rule} grants a bare interpreter/package-manager prefix"
    if _is_interpreter_exec(tokens):
        return f"{rule} grants arbitrary code execution"
    if len(tokens) > 1 and (tokens[0] == "uv" or tokens[0] in _TOOLCHAIN_MUTATING):
        if tokens[0] == "uv" and tokens[1] in _UV_MUTATING_SUBS:
            return f"{rule} grants `uv {tokens[1]}` (package/environment mutation)"
        if (tokens[0] in _TOOLCHAIN_MUTATING
                and tokens[1] in _TOOLCHAIN_MUTATING[tokens[0]]):
            return f"{rule} grants `{tokens[0]} {tokens[1]}` (toolchain mutation)"
        if tokens[0] == "uv" and tokens[1] == "run" and (
                _uv_run_grants_python_dash_c(tokens)
                or any(t in _UV_RUN_FETCH_FLAGS for t in tokens)):
            return f"{rule} collapses to `uv run python -c` access"
    return None


def validate(rules: list[str], *, allow=None, deny=None,
             copy_roots=None, download_hosts=None) -> list[str]:
    """Reject declared rules that would defeat the deny model.

    Returns one reason per refused entry (empty when the whole list is
    grantable). Refused: malformed rules, bare interpreters/package managers,
    interpreter exec forms (`python -c`, `uv run python -c` and the prefixes
    that still reach it), `uv` mutation subcommands, every `git push` prefix
    (push is granted per run by runner._push_grant, never by declaration), and
    anything that matches a deny entry — a deny-match is a directive asking
    for a forbidden operation, which is a human's call, not the sandbox's.
    A rule already covered by the allow list is accepted: the declaration
    grants nothing the run would not already have.

    `allow`/`deny` default to config.load_devin_rules() read at call time;
    `copy_roots`/`download_hosts` default to config.sandbox_settings() read at
    call time, so a `[sandbox]` edit applies to the very next approve. Tests
    inject them to exercise rule sets without touching the file.
    """
    if allow is None or deny is None:
        config_allow, config_deny = config.load_devin_rules()
        if allow is None:
            allow = config_allow
        if deny is None:
            deny = config_deny
    if copy_roots is None or download_hosts is None:
        config_roots, config_hosts, _inbox_max_mb = config.sandbox_settings()
        if copy_roots is None:
            copy_roots = config_roots
        if download_hosts is None:
            download_hosts = config_hosts
    deny_exec: list[list[str]] = []
    deny_other: list[str] = []
    for entry in deny:
        match = _EXEC_RE.match(entry)
        if match:
            deny_exec.append(match.group("prefix").lower().split())
        else:
            deny_other.append(entry.lower())
    problems = []
    for rule in rules:
        problem = _check_rule(rule, deny_exec, deny_other, allow,
                              copy_roots, download_hosts)
        if problem:
            problems.append(problem)
    return problems


# ---- the approve-time git gate ---------------------------------------------------------------
#
# 2026-09-24 13:32: Demo_Importer_Salvage_T1_T3 died on devin-laptop because its steps said
# `git cherry-pick` and the sandbox refuses it - after the approve, the worktree and the
# run's credits (laptop relay #45). A directive that tells a Devin run to use a git command
# the rules forbid is knowable from its text, so approve refuses it instead of the run.

_QUEUE_BLOCK_RE = queue_block.block_pattern(queue_block.START, queue_block.END)  # anchored — see its docstring
_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_CHAIN_RE = re.compile(r"&&|\|\||[;|]")
_SHELL_FENCES = frozenset({"", "bash", "sh", "shell", "console", "powershell", "pwsh", "ps1",
                           "ps", "cmd", "bat", "text"})
_RUN_BEFORE_RE = re.compile(r"\b(run|execute|type)\s*:?\s*$", re.IGNORECASE)
# A sentence that says NOT to run something names it without asking for
# it; the check is scoped to the sentence carrying the span's trigger
# (2026-10 mail #3582), so a "not" in an earlier sentence of the same
# line no longer hides a later "run `cmd`" instruction.
_NEGATION_RE = re.compile(
    r"\b(never|don'?t|do not|does not|must not|may not|cannot|can'?t|not|no|avoid|"
    r"forbid(?:den|s)?|refuse[sd]?|denied|instead of|without)\b", re.IGNORECASE)


#: Fences whose lines are commands a run would type. Untagged, `console` and
#: `text` fences hold expected output, schemas, JSON and pasted logs far more
#: often than shell — the general gate must not lint them as commands (the
#: 2026-09-25 review sweep flagged 38 of 172 real directives on exactly this).
#: `git_commands` keeps the looser _SHELL_FENCES: a git line in an output block
#: is still worth linting, git false positives are rare, and its tests stand.
_COMMAND_FENCES = frozenset({"bash", "sh", "shell", "powershell", "pwsh", "ps1",
                             "cmd", "bat"})
#: `$name = ...` is a PowerShell assignment, not a command — skipping it also
#: stops the `$`-prompt strip below turning `$start = Get-Date` into
#: `start = Get-Date`, which then matches the `Exec(start)` deny rule.
_PS_ASSIGN_RE = re.compile(r"^\$\w+\s*=")
#: Sections a human runs, never the dispatched run — "Robert's manual steps
#: (NOT Devin's)" and kin. A heading containing one of these skips the whole
#: section, until the next heading of the same or higher level (2026-09-25
#: amendment: the gate refused Rfd_Publish_Tool over a literal command inside
#: its manual-steps section, which no run was ever asked to execute).
_MANUAL_HEADING_RE = re.compile(r"manual steps|not devin|robert['’]s", re.IGNORECASE)
_HEADING_RE = re.compile(r"^(#{1,6})\s")
#: What may sit between two code spans for a run trigger to reach the second
#: one: "run `git fetch origin` and `git merge origin/main`" instructs BOTH,
#: and the `and`-joined span used to escape the gate entirely (2026-10 mail
#: #1579 - the merge boilerplate class). Anything else ends the trigger's
#: scope - the sentence moved on from instructing to describing.
_CONNECTOR_RE = re.compile(
    r"^(?:and|then|or|,|;|&|&&|\|\||and\s+then|and\s+also|"
    r"and\s+run|then\s+run|and\s+then\s+run)$", re.IGNORECASE)


def _prev_line_ran(prev_line: str) -> bool:
    """Did the previous line end on a run trigger?

    A hard wrap splits "run `cmd`" across the line break ("... Also run\n`cmd`")
    - the span leading the next line still instructs the run, and silently
    escaped the gate (2026-10 mail #1579 - ~7 directives' ungrantable self-lint
    steps). A heading, a fence marker, a blank line or a negated sentence
    ("Never run") is not a trigger. The negation check is sentence-scoped:
    "a full suite is not required for review. Also run" ends on a clean
    trigger even though an earlier sentence carries "not".
    """
    stripped = prev_line.strip()
    if not stripped or stripped.startswith(("#", "`")):
        return False
    if _RUN_BEFORE_RE.search(prev_line) is None:
        return False
    last_sentence = re.split(r"[.!?;:]", prev_line)[-1]
    return _NEGATION_RE.search(last_sentence) is None


def _command_lines(fragment: str) -> list[str]:
    """Split a chained shell fragment into clean individual command lines."""
    out = []
    for part in _CHAIN_RE.split(fragment):
        part = part.strip()
        if part.startswith("#") or _PS_ASSIGN_RE.match(part):
            continue                    # a comment line, or a PowerShell assignment
        cmd = part.lstrip("$>").strip()
        if cmd and len(cmd.split()) > 1:
            out.append(" ".join(cmd.split()))
    return out


def _join_wrapped_spans(lines: list[str]) -> list[str]:
    """Fold a code span that wraps onto the next line back onto one line.

    _CODE_SPAN_RE is per-line (`[^`\\n]+`): a span that opens on one line and
    closes on the next - "run `git rev-list --count\\nHEAD..origin/main`"
    (Verify_Result_Cache's commit-count check, mail #1607) - shows an opener
    with no close, then a closer with no open, and neither side matches: the
    command inside escapes the gate. When a non-fence line ends inside a span
    (odd backtick count) and the very next line holds the closing backtick,
    join the pair with a space so the span matches whole. A next line with no
    backtick, or a heading, leaves the opener dangling as dead text - the same
    miss as before, and a heading keeps its own line for the manual-steps and
    needs-section checks.
    """
    out: list[str] = []
    fence = False
    open_span = False                     # the previous line ended inside a span
    for raw in lines:
        if _FENCE_RE.match(raw):
            fence = not fence
            open_span = False             # a fence marker is never span content
            out.append(raw)
            continue
        if fence:
            out.append(raw)
            continue
        if open_span:
            if "`" in raw and _HEADING_RE.match(raw) is None:
                out[-1] += " " + raw
                open_span = raw.count("`") % 2 == 0
            else:
                out.append(raw)
                open_span = False         # the opener never closed - dead text
            continue
        out.append(raw)
        open_span = raw.count("`") % 2 == 1
    return out


def _commands_in(text: str, *, predicate, fences=_SHELL_FENCES) -> list[str]:
    """The commands a directive tells its run to execute: lines of a shell-fenced block
    (```, ```bash/sh/powershell/...), and code spans the run trigger ("run"/"execute"/"type")
    reaches - directly before the span, across a connector on the same line ("run `a` and
    `b`"), or across a hard line wrap ("... Also run\n`b`"); a span that itself wraps
    ("run `git a\nb`") is first folded onto one line by _join_wrapped_spans. A span
    anywhere else usually
    describes what the code being built does (`git pull` in the auto-updater's spec), which
    the run never types; a dry run over 201 directives flagged 13 such specs when every span
    counted. Outside the queue block and `## Sandbox needs`, and never in a sentence
    that says not to (the check is scoped to the sentence carrying the span's
    trigger, not the whole line)."""
    body = _QUEUE_BLOCK_RE.sub("", text or "")
    found: list[str] = []
    fence = None                          # None outside a fence, else its language
    in_needs = False
    skip_level = None                     # heading level of a not-for-the-run section
    lines = _join_wrapped_spans(body.splitlines())
    for i, line in enumerate(lines):
        if _FENCE_RE.match(line):
            fence = None if fence is not None else line.strip().lstrip("`").strip().lower()
            continue
        if fence is None and line.startswith("#"):
            heading = _HEADING_RE.match(line)
            if heading:
                level = len(heading.group(1))
                if skip_level is not None and level <= skip_level:
                    skip_level = None
                if _MANUAL_HEADING_RE.search(line):
                    skip_level = level
            in_needs = bool(_NEEDS_HEADING_RE.match(line.strip())) or (
                in_needs and not _SECTION_END_RE.match(line))
            continue
        if in_needs or skip_level is not None:
            continue
        if fence is not None:
            if fence in fences:
                for cmd in _command_lines(line):
                    if predicate(cmd):
                        found.append(cmd)
            continue
        # A run trigger's scope is wider than the text right before one span:
        # it carries across a connector to the next span on the same line
        # ("run `a` and `b`") and across a hard line wrap ("... Also run\n`b`").
        # Both used to end extraction at the first span, hiding deny-listed
        # commands the directive plainly instructs (2026-10 mail #1579).
        prev_line = lines[i - 1] if i else ""
        chain = False                     # a run trigger already fired on this line
        prev_end = 0                      # end offset of the previous code span
        for match in _CODE_SPAN_RE.finditer(line):
            led = _RUN_BEFORE_RE.search(line[:match.start()]) is not None
            if not led and chain:
                led = _CONNECTOR_RE.fullmatch(
                    line[prev_end:match.start()].strip()) is not None
            if not led and not line[:match.start()].strip():
                led = _prev_line_ran(prev_line)
            # Sentence-scoped negation, mirroring _prev_line_ran: a "not" in
            # the sentence carrying the span's trigger stops it; one in an
            # earlier sentence does not (2026-10 mail #3582).
            last_sentence = re.split(r"[.!?;:]", line[:match.start()])[-1]
            if _NEGATION_RE.search(last_sentence):
                led = False
            chain = chain or led
            prev_end = match.end()
            if not led:
                continue
            cmds = _command_lines(match.group(1))
            # A span led by `@name` is this workspace's chat-address form
            # (Watch_Group_Chat_Directive.md §2.1), never a shell command.
            if cmds and cmds[0].split()[0].startswith("@"):
                continue
            for cmd in cmds:
                if predicate(cmd):
                    found.append(cmd)
    return list(dict.fromkeys(found))


def git_commands(text: str) -> list[str]:
    """Git commands extracted from a directive's runnable prose."""
    return _commands_in(text, predicate=lambda cmd: cmd.lower().startswith("git "))


def declared_commands(text: str) -> list[str]:
    """All commands extracted from a directive's runnable prose — tagged shell
    fences and code spans after run/execute only; untagged/console/text fences
    are output, not commands."""
    return _commands_in(text, predicate=lambda cmd: True, fences=_COMMAND_FENCES)


def _prefix_hit(tokens: list[str], rules) -> str | None:
    for rule in rules:
        inner = _exec_inner(rule)
        if inner and _is_prefix(inner.lower().split(), tokens):
            return rule
    return None


def _refused_reasons(commands: list[str], allow, deny, text) -> list[str]:
    """One reason per command a Devin run would be refused: a deny rule matches it,
    or no allow rule (nor the directive's own declared need) covers it. A push is
    judged by the deny rules alone - its grant is the run's own branch, made per run.
    """
    granted = list(allow) + parse_needs(text or "").rules
    out = []
    for cmd in commands:
        tokens = cmd.lower().split()
        hit = _prefix_hit(tokens, deny)
        if hit:
            out.append(f"`{cmd}` matches deny rule {hit}")
        elif (len(tokens) < 2 or tokens[0] != "git" or tokens[1] != "push") and not _prefix_hit(tokens, granted):
            out.append(f"`{cmd}` is not on the Devin allow list")
    return out


def refused_git(text: str, *, allow=None, deny=None) -> list[str]:
    """One reason per git command in `text` a Devin run would be refused."""
    if allow is None or deny is None:
        config_allow, config_deny = config.load_devin_rules()
        allow = config_allow if allow is None else allow
        deny = config_deny if deny is None else deny
    return _refused_reasons(git_commands(text), allow, deny, text)


def refused_commands(text: str, *, allow=None, deny=None) -> list[str]:
    """One reason per command in `text` a Devin run would be refused, git or otherwise.

    The general sweep reads only tagged shell fences and run-spans - bare,
    console and text fences hold output, not commands. Git keeps its looser
    extraction on top (`git_commands` also reads untagged fences): a `git` line
    in an output block is still an instruction, and the git-only gate's reach
    is the pre-existing approve behavior this generalization must not narrow.
    """
    if allow is None or deny is None:
        config_allow, config_deny = config.load_devin_rules()
        allow = config_allow if allow is None else allow
        deny = config_deny if deny is None else deny
    commands = declared_commands(text)
    commands += [cmd for cmd in git_commands(text) if cmd not in commands]
    return _refused_reasons(commands, allow, deny, text)
