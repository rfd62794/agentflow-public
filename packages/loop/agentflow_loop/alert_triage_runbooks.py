"""Alert triage runbooks: the runbook model, the loader, the read-only
command allowlist and (phase 2) the auto-fix schema (split out of
alert_triage.py to keep modules small).

A write command anywhere in a runbook's `diagnose` list refuses the whole
file: a loaded runbook's diagnose steps can only read. Phase 2 adds
`action: auto_fix`: the runbook may then carry a `fix` list of fixed argv
steps (still never a shell string, still nothing from alert text), a
`rollback` note, a `verify` check and Robert's sign-off
(`approved_by: robert` with a date plus `fix_sha256` matching the
computed `fix_hash`, so the signature covers the fix content). Unsigned
auto_fix runbooks load but
are diagnose-only at the gate; the gate, not the loader, enforces sign-off.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from agentflow_loop.alert_triage import Alert

RUN_TAG_LOCAL = "tower"
RUN_TAG_GCS = "gcs"

# The read-only command allowlist (WP3). Anything else in a runbook's diagnose
# list makes the whole runbook unloadable - a runbook that wants a write is a
# phase-2 artifact, not a P1 runbook.
_WRITE_TOKENS = frozenset({
    "rm", "rmdir", "mv", "cp", "dd", "tee", "truncate", "chmod", "chown",
    "chgrp", "ln", "mkdir", "touch", "install", "kill", "killall", "pkill",
    "shutdown", "reboot", "halt", "poweroff", "restart", "start", "stop",
    "enable", "disable", "mask", "unmask", "reload", "daemon-reload",
    "delete", "purge", "remove", "erase", "wipe", "mkfs", "mount", "umount",
    "set", "unset", "apply", "patch", "update", "upgrade", "write", "edit",
    "sed", "awk", "perl", "python", "python3", "pip", "apt", "apt-get",
    "systemctl",     # gated by its own rule below - only `status` passes
    "psql",          # gated by its own rule below - only SELECT passes
    "drop", "alter", "create", "insert", "grant", "revoke", "vacuum",
    "reindex", "detach", "attach", "import", "export", "restore", "recover",
    "flush", "sync", "rotate", "clean", "clear", "reset", "init", "deploy",
    "put", "post", "rsync", "scp", "ssh-add", "gcloud", "gsutil", "gs", "bq",
    "git", "gh", "curl", "wget",
})
_SHELL_TOKENS = frozenset({";", "&&", "||", "|", ">", ">>", "<", "`", "\n", "\r"})
_PSQL_WRITE = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|vacuum|"
    r"reindex|refresh|comment|copy|cluster|discard|do|execute|call|prepare|"
    r"deallocate|listen|notify|unlisten|load|set|reset|checkpoint|cluster|"
    r"explain\s+analyze)\b", re.IGNORECASE)
_JOURNALCTL_DENIED = re.compile(r"--(vacuum|rotate|flush|sync|header|setup|verify)")

# Fix steps are the phase-2 shape: still fixed argv lists, but the verbs are
# writes by definition, so the READ-ONLY allowlist does not apply. What does
# apply: no shells or interpreters (a `bash -c` or `python -c` is a shell
# string in argv clothing), no network fetchers, and nothing that deploys or
# edits config - P2 never deploys (P5's word).
_FIX_DENY_HEADS = frozenset({
    "sh", "bash", "zsh", "csh", "ksh", "dash", "fish", "eval", "exec",
    "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
    "python", "python3", "python.exe", "perl", "ruby", "node", "php",
    "ssh", "scp", "sftp", "sudo", "su", "doas", "runas",
    "git", "gh", "curl", "wget", "docker", "kubectl", "helm",
    "npm", "npx", "yarn", "pnpm", "pip", "pip3", "apt", "apt-get",
    "yum", "dnf", "brew", "rsync",
    # command runners a fix never needs: watch runs its command through a
    # shell; parallel/chrt/taskset/flock/chroot/unshare/nsenter wrap or
    # re-scope a command the same way the unwrapped set below does, and
    # flock -c takes a shell string - the whole family is refused rather
    # than parsed (review blocker on PR #1034).
    "watch", "parallel", "chrt", "taskset", "flock", "chroot", "unshare",
    "nsenter", "unbuffer", "expect", "script",
})

# Launcher wrappers a fix argv may open with. _fix_inner peels them so the
# head checks judge the command that actually runs - `env bash -c id` or
# `timeout 5 sh -c id` cannot launder a denied head past _FIX_DENY_HEADS.
# The value is (options that consume the NEXT argv token, non-flag tokens
# to skip before the command: timeout's DURATION). env is special-cased
# (NAME=value assignments, and -S/--split-string hides a whole command
# line in one string - refused outright).
_FIX_UNWRAP = {
    "xargs": ({"-a", "-d", "-E", "-e", "-I", "-J", "-L", "-l", "-n", "-P",
               "-s", "--arg-file", "--delimiter", "--eof", "--replace",
               "--max-lines", "--max-args", "--max-procs", "--max-chars",
               "--process-slot-var"}, 0),
    "nohup": (set(), 0),
    "setsid": (set(), 0),
    "timeout": ({"-k", "--kill-after", "-s", "--signal"}, 1),
    "nice": ({"-n", "--adjustment"}, 0),
    "stdbuf": ({"-i", "-o", "-e", "--input", "--output", "--error"}, 0),
    "ionice": ({"-c", "-n", "-p", "-P", "-u", "--class", "--classdata",
                "--pid", "--pgid", "--uid"}, 0),
}
_FIX_UNWRAPPERS = frozenset({"env", *_FIX_UNWRAP})
_ENV_VALUE_OPTS = {"-u", "--unset", "-C", "--chdir"}
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

# P2 never deploys and never deletes cloud resources (the directive's own
# boundary - deploys belong to P5). The only gcloud write a fix may run is
# the guarded `storage rm` object-delete; a deploy/delete verb - exact or
# hyphenated (`delete-access-config`) - anywhere in a gcloud fix argv
# refuses the step at load. It is not a write class the runbook can name
# its way past (review blocker on PR #1034).
_FIX_GCLOUD_DEPLOY_DELETE = re.compile(r"^(?:deploy|delete)(?:-|$)")


def _env_inner(argv: list[str]) -> list[str] | None:
    """env's command argv: skip options and NAME=value assignments. -S /
    --split-string hides a whole command line inside one string - None,
    the caller refuses what it cannot verify."""
    i, opts = 1, True
    while i < len(argv):
        a = argv[i]
        if opts and a == "--":
            opts = False
            i += 1
            continue
        if opts and (a in ("-S", "--split-string")
                     or a.startswith("--split-string=")
                     or (a.startswith("-S") and len(a) > 2)):
            return None
        if opts and a in _ENV_VALUE_OPTS:
            i += 2
            continue
        if opts and (a.startswith(("--unset=", "--chdir="))
                     or (a[:2] in ("-u", "-C") and len(a) > 2)
                     or (a.startswith("-") and a != "-")):
            i += 1
            continue
        if a == "-" or _ENV_ASSIGN.match(a):
            i += 1
            continue
        return argv[i:]
    return []


def _unwrap_once(argv: list[str]) -> list[str] | None:
    """argv minus one launcher wrapper -> the inner argv ([] = the wrapper
    carries no command, None = cannot be verified)."""
    head = _basename(argv[0])
    if head == "env":
        return _env_inner(argv)
    value_opts, skip_values = _FIX_UNWRAP[head]
    i, opts, skipped = 1, True, 0
    while i < len(argv):
        a = argv[i]
        if opts and a == "--":
            opts = False
            i += 1
            continue
        if opts and a in value_opts:
            i += 2
            continue
        if opts and a.startswith("-") and a != "-":
            i += 1
            continue
        if skipped < skip_values:
            skipped += 1
            i += 1
            continue
        return argv[i:]
    return []


def _fix_inner(argv: list[str]) -> list[str] | None:
    """argv with launcher wrappers peeled (bounded at 8 - a deeper nest is
    refused rather than trusted). None when a wrapper cannot be verified."""
    argv = list(argv)
    for _ in range(8):
        if not argv or _basename(argv[0]) not in _FIX_UNWRAPPERS:
            return argv
        inner = _unwrap_once(argv)
        if inner is None:
            return None
        if not inner:
            return []
        argv = inner
    return None


def _basename(arg: str) -> str:
    """argv[0] without its directory - '/bin/bash' denies like 'bash'."""
    return re.split(r"[/\\]", arg)[-1]


class RunbookError(ValueError):
    """A runbook that fails validation: skipped, never a triage failure."""


@dataclass
class DiagnoseStep:
    where: str               # tower | gcs | a host name (host-1 via gcloud ssh)
    argv: tuple[str, ...]
    # fix steps only: for a `gcloud storage rm`/`gsutil rm` glob step, the
    # executor resolves the glob against a live listing and deletes only the
    # objects older than this many days ("delete only objects the runbook
    # names by prefix and age"). 0 means the step runs unconditionally.
    older_than_days: float = 0.0


@dataclass
class Runbook:
    code: str
    file: str
    version: str
    owner_repo: str
    severity: str
    action: str              # diagnose_only | needs_robert | auto_fix
    real_if: tuple[str, ...]
    noise_if: tuple[str, ...]
    diagnose: tuple[DiagnoseStep, ...]
    verify: tuple[str, ...]
    escalate_after: str
    # --- phase 2 (all empty for diagnose_only/needs_robert runbooks) ---
    fix: tuple[DiagnoseStep, ...] = ()
    verify_steps: tuple[DiagnoseStep, ...] = ()   # read-only; parsed from dict verify entries
    rollback: str = ""
    approved_by: str = ""
    approved_date: str = ""
    fix_sha256: str = ""        # declared sign-off hash; must equal fix_hash
    fix_hash: str = ""          # computed fingerprint of the fix content
    verify_after_minutes: float = 10.0
    write_classes: tuple[str, ...] = ()
    size_bound: str = ""
    idempotent: bool = False
    fix_env: tuple[str, ...] = ()


def _fm(text: str) -> dict:
    """YAML front matter of a runbook: between the first two --- lines."""
    if not text.startswith("---"):
        raise RunbookError("no front matter (file must start with ---)")
    end = text.find("\n---", 3)
    if end < 0:
        raise RunbookError("unterminated front matter")
    import yaml
    data = yaml.safe_load(text[3:end]) or {}
    if not isinstance(data, dict):
        raise RunbookError("front matter is not a mapping")
    return data


def _lines(value) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(ln for ln in (ln.strip() for ln in value.splitlines()) if ln)
    return tuple(str(x).strip() for x in value if str(x).strip())


def _argv(cmd) -> list[str]:
    """A diagnose command as argv: a YAML list verbatim, or a string shlex'd.
    Either way it is an argv array - nothing here is ever joined for a shell."""
    if isinstance(cmd, (list, tuple)):
        if not cmd or not all(isinstance(x, (str, int, float)) for x in cmd):
            raise RunbookError(f"diagnose argv must be non-empty scalars: {cmd!r}")
        return [str(x) for x in cmd]
    if isinstance(cmd, str):
        try:
            return shlex.split(cmd)
        except ValueError as exc:
            raise RunbookError(f"diagnose command does not lex: {exc}") from exc
    raise RunbookError(f"diagnose command must be a list or string: {cmd!r}")


def _metachars(argv: list[str]) -> str | None:
    for arg in argv:
        if arg in _SHELL_TOKENS or arg.startswith("$(") or "`" in arg:
            return arg
    return None


def _check_argv(argv: list[str]) -> str | None:
    """None when the argv is inside the read-only allowlist; the refusal reason
    otherwise. The allowlist is the directive's own: cat, ls, systemctl status,
    journalctl --no-pager, select-only psql, gcloud list/describe/read (+ the
    ssh/compute wrapper), gsutil / gcloud storage ls/cat."""
    if not argv:
        return "empty command"
    head = argv[0]
    if head in ("cat", "ls", "tail", "head", "wc"):
        return None if len(argv) > 1 and not _metachars(argv) else "needs a path, no pipes"
    if head == "systemctl":
        return None if len(argv) > 1 and argv[1] == "status" and len(argv) > 2 \
            else "systemctl allows only `status <unit>`"
    if head == "journalctl":
        if "--no-pager" not in argv:
            return "journalctl requires --no-pager"
        if _JOURNALCTL_DENIED.search(" ".join(argv)):
            return "journalctl flags are read-only only (no vacuum/rotate/flush/sync)"
        return None
    if head == "psql":
        return _check_psql(argv)
    if head == "gsutil":
        return None if len(argv) > 1 and argv[1] in ("ls", "cat") \
            else "gsutil allows only ls / cat"
    if head == "gcloud":
        return _check_gcloud(argv)
    return f"{head!r} is not in the read-only allowlist"


def _psql_query(argv: list[str]) -> str | None:
    """The -c/--command argument of a psql argv, or None."""
    for i, arg in enumerate(argv):
        if arg in ("-c", "--command") and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("--command="):
            return arg.split("=", 1)[1]
    return None


def _check_psql(argv: list[str]) -> str | None:
    """psql only when its -c/--command argument is a single SELECT statement."""
    query = _psql_query(argv)
    if query is None:
        return "psql requires -c/--command with one SELECT"
    body = query.strip().rstrip(";").strip()
    if ";" in body:
        return "psql -c allows a single statement only"
    if not re.match(r"(?is)^\s*(select|with)\b", body):
        return "psql -c allows SELECT (or WITH) only"
    if _PSQL_WRITE.search(body):
        return "psql query contains a write keyword"
    return None


# gcloud's read verbs. The verb must sit in the verb SLOT - the last
# positional arg for `... list|read|info|get-*` forms, second-to-last for
# `... describe NAME` forms - and no write verb may appear as ANY
# positional arg: `gcloud compute instances delete describe` is a delete,
# not a describe (review blocker on PR #1034).
_GCLOUD_READ_VERBS = frozenset({
    "list", "describe", "read", "get-iam-policy", "info", "get-value",
    "get-config"})
_GCLOUD_WRITE_VERBS = frozenset({
    "activate", "add", "add-iam-policy-binding", "attach", "call", "create",
    "delete", "deploy", "detach", "disable", "enable", "export", "failover",
    "import", "move", "patch", "promote", "publish", "remove",
    "remove-iam-policy-binding", "replace", "reset", "resize", "restart",
    "resume", "revoke", "rollback", "rsync", "scp", "set", "ssh", "start",
    "stop", "suspend", "update", "upload"})


def _gcloud_write_token(arg: str) -> bool:
    """A positional that IS a write verb, or whose leading hyphen-segment
    is one: gcloud's mutating subcommands are hyphenated compounds
    (`delete-access-config`, `update-traffic`, `set-iam-policy`,
    `reset-windows-password`) that an exact-token denylist misses, and
    they still smuggle a write past a trailing read verb
    (`... delete-access-config vm list`). Review blocker on PR #1034."""
    return arg in _GCLOUD_WRITE_VERBS \
        or arg.split("-", 1)[0] in _GCLOUD_WRITE_VERBS


def _check_gcloud(argv: list[str]) -> str | None:
    """gcloud allows list/describe/read verbs plus the storage ls/cat shortcut
    and the compute ssh wrapper this module itself builds (the remote argv is
    validated separately, before wrapping)."""
    rest = [a for a in argv[1:] if not a.startswith("-")]
    if len(argv) > 2 and argv[1] == "compute" and argv[2] == "ssh":
        return "compute ssh is added by the runner, not the runbook"
    if len(rest) >= 2 and rest[0] == "storage":
        return None if rest[1] in ("ls", "cat") else "gcloud storage allows only ls / cat"
    if len(rest) >= 2 and rest[0] == "logging":
        return None if rest[1] == "read" else "gcloud logging allows only read"
    if len(rest) < 2:
        return "gcloud allows only `... list|describe|read` and `storage ls|cat`"
    if any(_gcloud_write_token(a) for a in rest):
        return "gcloud argv contains a write verb"
    # The read verb must sit in the verb slot: last positional arg for the
    # `list|read|info|get-*` forms, second-to-last for `describe NAME` (and
    # the other name-taking reads). A read verb used as a resource NAME in
    # a write command never reaches here - the denylist above refuses it.
    if rest[-1] in _GCLOUD_READ_VERBS or rest[-2] in _GCLOUD_READ_VERBS:
        return None
    return "gcloud allows only `... list|describe|read` and `storage ls|cat`"


def _check_step(where: str, argv: list[str]) -> str | None:
    """A whole diagnose step: bad where-tag or argv -> the refusal reason."""
    if not isinstance(where, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", where or ""):
        return f"bad run target {where!r}"
    bad = _metachars(argv)
    if bad is not None:
        return f"shell metacharacter {bad!r} in argv"
    if _check_argv(argv) is not None:
        return _check_argv(argv)
    return None


# --- phase 2: the fix list -----------------------------------------------------


def _check_psql_fix(argv: list[str]) -> str | None:
    """A psql fix is still one statement - a fix list is not a script."""
    query = _psql_query(argv)
    if query is None:
        return "psql fix requires -c/--command with one statement"
    if ";" in query.strip().rstrip(";"):
        return "psql fix allows a single statement only"
    return None


def _is_gcs_rm(argv: list[str]) -> bool:
    """A `gcloud storage rm`/`gsutil rm` step on a gs:// target - the only
    shape an older_than_days guard knows how to list."""
    if argv[:1] == ["gsutil"] and len(argv) > 2 and argv[1] == "rm":
        return any(a.startswith("gs://") for a in argv[2:])
    return (len(argv) > 3 and argv[:3] == ["gcloud", "storage", "rm"]
            and any(a.startswith("gs://") for a in argv[3:]))


def _check_fix_step(where: str, argv: list[str],
                    older_than_days: float = 0.0) -> str | None:
    """A whole fix step -> the refusal reason, or None. Fix argv is a fixed
    command list: no metacharacters, no shell/interpreter heads (after
    peeling launcher wrappers like env/timeout/xargs), nothing that
    deploys or deletes cloud resources - P2 never deploys. Unlike
    `diagnose` there is no read-only allowlist - writes are the point -
    so each step is also classified for the write-class gate
    (alert_triage_autofix.fix_write_class)."""
    if not isinstance(where, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", where or ""):
        return f"bad run target {where!r}"
    if not argv:
        return "empty fix command"
    bad = _metachars(argv)
    if bad is not None:
        return f"shell metacharacter {bad!r} in fix argv"
    inner = _fix_inner(argv)
    if inner is None:
        return "fix launcher wrapper cannot be verified"
    if not inner:
        return "fix step is a launcher with no command"
    head = _basename(inner[0])
    if head in _FIX_DENY_HEADS:
        return f"fix head {head!r} is a shell, interpreter or deploy tool"
    if head == "psql":
        return _check_psql_fix(inner)
    if head == "gcloud" and len(inner) > 2 and inner[1:3] == ["compute", "ssh"]:
        return "compute ssh is added by the runner, not the runbook"
    if head == "gcloud":
        pos = [a for a in inner[1:] if not a.startswith("-")]
        if any(_FIX_GCLOUD_DEPLOY_DELETE.match(a) for a in pos):
            return "P2 never deploys or deletes cloud resources"
    if older_than_days and (inner != argv or not _is_gcs_rm(inner)):
        return ("older_than_days guards only `gcloud storage rm`/`gsutil rm` "
                "on a gs:// target (use find -mtime for filesystems)")
    return None


def _steps(entries, name: str, check, *, fix: bool = False) -> list[DiagnoseStep]:
    """One {run, cmd[, older_than_days]} list -> DiagnoseSteps, `check`
    supplying the refusal reason. fix=True parses the older_than_days guard
    and runs the fix rules; False is the read-only diagnose/verify path."""
    steps = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            raise RunbookError(f"{name} entry is not a table: {entry!r}")
        where = str(entry.get("run") or RUN_TAG_LOCAL).strip()
        argv = _argv(entry.get("cmd"))
        older = 0.0
        if fix:
            try:
                older = float(entry.get("older_than_days") or 0)
            except (TypeError, ValueError) as exc:
                raise RunbookError(
                    f"older_than_days is not a number: {entry!r}") from exc
            why = check(where, argv, older)
        else:
            why = check(where, argv)
        if why is not None:
            raise RunbookError(why)
        steps.append(DiagnoseStep(where=where, argv=tuple(argv),
                                  older_than_days=older))
    return steps


def _verify_parts(entries) -> tuple[tuple[str, ...], list[dict]]:
    """The `verify` key holds read-only check tables plus optional plain
    lines of prose. Returns (prose lines, table entries)."""
    lines, tables = [], []
    if isinstance(entries, str):
        return tuple(ln for ln in (x.strip() for x in entries.splitlines())
                     if ln), tables
    for entry in entries or []:
        if isinstance(entry, dict):
            tables.append(entry)
        elif str(entry).strip():
            lines.append(str(entry).strip())
    return tuple(lines), tables


def load_runbook(path: Path) -> Runbook:
    """Parse + validate one runbook. A write command anywhere in `diagnose`
    refuses the whole file - diagnose stays read-only. `auto_fix` runbooks
    load with their fix schema validated; the sign-off gate (not the loader)
    keeps them diagnose-only until Robert approves them."""
    from agentflow_loop.alert_triage_autofix import fix_content_hash
    text = Path(path).read_text(encoding="utf-8")
    fm = _fm(text)
    code = str(fm.get("code") or Path(path).stem).strip()
    if not re.fullmatch(r"[a-zA-Z0-9_.:-]+", code):
        raise RunbookError(f"bad code {code!r}")
    action = str(fm.get("action") or "diagnose_only").strip()
    if action not in ("diagnose_only", "needs_robert", "auto_fix"):
        raise RunbookError(f"action {action!r} is not a known action")
    name = Path(path).name
    try:
        steps = _steps(fm.get("diagnose"), "diagnose", _check_step)
        fix_steps = _steps(fm.get("fix"), "fix", _check_fix_step, fix=True)
        verify_lines, verify_tables = _verify_parts(fm.get("verify"))
        verify_steps = _steps(verify_tables, "verify", _check_step)
    except RunbookError as exc:
        raise RunbookError(f"{name}: {exc}") from exc
    if action == "auto_fix":
        if not fix_steps:
            raise RunbookError(f"{name}: auto_fix needs a `fix` command list")
        if not str(fm.get("rollback") or "").strip():
            raise RunbookError(f"{name}: auto_fix needs a `rollback` note")
    try:
        verify_after = float(fm.get("verify_after") or 10)
    except (TypeError, ValueError) as exc:
        raise RunbookError(f"{name}: verify_after is not minutes") from exc
    write_classes = tuple(str(x).strip() for x in fm.get("write_classes") or []
                          if str(x).strip())
    fix_env = tuple(str(x).strip() for x in fm.get("fix_env") or []
                    if str(x).strip())
    size_bound = str(fm.get("size_bound") or "")
    rollback = str(fm.get("rollback") or "")
    idempotent = bool(fm.get("idempotent"))
    return Runbook(
        code=code, file=name, version=str(fm.get("version") or "0"),
        owner_repo=str(fm.get("owner_repo") or ""), severity=str(fm.get("severity") or ""),
        action=action, real_if=_lines(fm.get("real_if")), noise_if=_lines(fm.get("noise_if")),
        diagnose=tuple(steps), verify=verify_lines,
        escalate_after=str(fm.get("escalate_after") or ""),
        fix=tuple(fix_steps), verify_steps=tuple(verify_steps),
        rollback=rollback,
        approved_by=str(fm.get("approved_by") or ""),
        approved_date=str(fm.get("approved_date") or ""),
        fix_sha256=str(fm.get("fix_sha256") or ""),
        fix_hash=fix_content_hash(
            fix_steps, verify_steps, write_classes, size_bound,
            idempotent, fix_env, rollback, verify_after),
        verify_after_minutes=verify_after,
        write_classes=write_classes,
        size_bound=size_bound,
        idempotent=idempotent,
        fix_env=fix_env)


def load_runbooks(directory: Path) -> dict[str, Runbook]:
    """code -> Runbook for every valid file. Invalid files are skipped (the
    alert naming them lands `unknown - invalid runbook` via _for())."""
    out: dict[str, Runbook] = {}
    try:
        files = sorted(Path(directory).glob("*.md"))
    except OSError:
        return out
    for path in files:
        if path.name.startswith("_") or path.name == "README.md":
            continue
        try:
            rb = load_runbook(path)
        except (OSError, RunbookError):
            continue
        out[rb.code] = rb
    return out


def runbook_for(books: dict[str, Runbook], alert: Alert) -> Runbook | None:
    """The runbook an alert resolves to. Candidates, first hit wins:
    AUDIT:<check> -> <check>; the feed `instance` (EVENT:<key> keys); the
    service name (service-scoped runbooks like nightly-cost-check); the raw code
    (generic codes like STALE)."""
    names = []
    if alert.code.startswith("AUDIT:"):
        names.append(alert.code.split(":", 1)[1])
    names += [alert.instance, alert.service, alert.code]
    for name in names:
        if name and name in books:
            return books[name]
    return None
