"""`agentflow secrets set|check` internals (Secrets_Set_Command_Directive): the
secrets-file line edit, the backup+ACL dance, the audit line, and the doctor
env-shadow helper - everything except argparse and the live prompt.

A secret value is never an argv element, an env var the command sets, part of a
log line, an exception message or a repr. `set` prints only `set NAME (len N)`;
`check` prints presence and length; the audit line carries metadata only.
Tests inject reader/run/out so no real icacls, prompt or secrets file is ever
touched.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

_NAME_OK = re.compile(r"^[A-Z][A-Z0-9_]*$")
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_KEEP_BACKUPS = 5


def read_secret_ex(path, name: str) -> tuple[str | None, int]:
    """(value, count) - the first `NAME=` line's value and how many lines carry
    that name. Unlike doctor.read_secret (which stays for its own callers) this
    counts every match so `set` can name the duplicates it did not touch."""
    first, count = None, 0
    try:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() == name:
                count += 1
                if first is None and value.strip():
                    first = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return first, count


def _read_value(getpass_fn=None, stdin=None) -> str:
    """The value from the hidden prompt on a TTY, else one line of stdin. It is
    never an argv element and never an env var the command sets."""
    stdin = sys.stdin if stdin is None else stdin
    if stdin.isatty():
        return (getpass_fn or getpass.getpass)(prompt="value: ")
    return stdin.readline().rstrip("\r\n")


def _default_run(argv) -> SimpleNamespace:
    r = subprocess.run(argv, capture_output=True, text=True, timeout=30,
                       stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    return SimpleNamespace(returncode=r.returncode, stdout=r.stdout or "",
                           stderr=r.stderr or "")


def _backup_path(path: Path, now: datetime) -> Path:
    """`<file>.bak-<ts>`; two sets inside one second get `-2`, `-3`, ... so a
    second set never overwrites the first's backup."""
    stamp = now.strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.bak-{stamp}")
    n = 1
    while candidate.exists():
        n += 1
        candidate = path.with_name(f"{path.name}.bak-{stamp}-{n}")
    return candidate


def _prune_backups(path: Path, keep: int = _KEEP_BACKUPS) -> None:
    backups = sorted(path.parent.glob(f"{path.name}.bak-*"), reverse=True)
    for old in backups[keep:]:
        try:
            old.unlink()
        except OSError:
            pass


def _replace_named_line(raw: bytes, name: str, value: str, nl: bytes):
    """(new_bytes, matched_line_numbers). Byte-for-byte on every line that is
    not the first `NAME=`; `export NAME=` lines are left alone."""
    needle = name.encode()
    lines = raw.splitlines(keepends=True)
    matched = []
    for i, line in enumerate(lines):
        body = line.rstrip(b"\r\n")
        key, sep, _ = body.partition(b"=")
        if sep and key.strip() == needle:
            matched.append(i + 1)
            if len(matched) == 1:
                lines[i] = needle + b"=" + value.encode() + line[len(body):]
    if not matched:
        if lines and not lines[-1].endswith((b"\n", b"\r\n")):
            lines[-1] += nl
        lines.append(needle + b"=" + value.encode() + nl)
    return b"".join(lines), matched


def _capture_acl(path: Path, run) -> tuple[Path | None, bool]:
    """Windows: save the file's ACL beside it (icacls /save) so the replace can
    be undone permission-wise. (save, True) on success, (None, True) on POSIX,
    (None, False) when /save fails - a failed save must abort before the
    replace, or the file's ACL is silently lost."""
    if os.name != "nt":
        return None, True
    save = path.with_name(path.name + ".acl")
    r = run(["icacls", str(path), "/save", str(save)])
    if getattr(r, "returncode", 1) != 0:
        return None, False
    return save, True


def _write_secured(path: Path, data: bytes, run, user: str) -> int:
    """Create `path` empty, tighten it to owner-only, THEN write the secret
    bytes - a .bak or the swap tmp must never hold a secret under loose
    perms, not even for the write's duration. 0 ok; a nonzero tighten means
    the bytes were not written."""
    path.touch(exist_ok=True)
    if os.name == "nt":
        r = run(["icacls", str(path), "/inheritance:r", "/grant:r",
                 f"{user}:F"])
        if getattr(r, "returncode", 1) != 0:
            return 1
    else:
        try:
            os.chmod(path, 0o600)
        except OSError:
            return 1
    path.write_bytes(data)
    return 0


def _apply_acl(path: Path, *, save: Path | None, mode: int, run,
               new_file: bool, user: str) -> int:
    """Restore a captured ACL, or tighten a new file to owner-only. 0 ok;
    anything else is a failure the caller must report (the spec: never leave
    the file world-readable silently)."""
    if os.name != "nt":
        try:
            os.chmod(path, 0o600 if new_file else mode)
            return 0
        except OSError:
            return 1
    if new_file:
        r = run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"])
    else:
        r = run(["icacls", str(path.parent), "/restore", str(save)])
    return getattr(r, "returncode", 1)


def _parent_name() -> str:
    """The parent process name via psutil when it can, else ""."""
    try:
        import psutil
        return psutil.Process(os.getppid()).name() or ""
    except Exception:                                                    # noqa: BLE001
        return ""


def _audit(settings, name: str, value_len: int, backup: str, out,
           parent_namer=None) -> None:
    """One JSON line to <state_dir>/secrets-audit.jsonl: who/when/what, never
    the value or a hash of it. A failure is a warning, never a rollback."""
    line = json.dumps({
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "actor": getpass.getuser(), "host": platform.node(),
        "pid": os.getpid(), "ppid": os.getppid(),
        "parent": (parent_namer or _parent_name)(),
        "name": name, "len": value_len, "action": "set", "backup": backup})
    try:
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        with open(settings.state_dir / "secrets-audit.jsonl", "a",
                  encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError as exc:
        out(f"warning: audit line not written ({exc})")


def set_secret(settings, name: str, *, reader=None, run=None, out=print,
               now=None, user=None, parent_namer=None) -> int:
    """`agentflow secrets set <NAME>`. Exit 1 on any refusal."""
    if not _NAME_OK.fullmatch(name):
        out(f"secrets set: {name!r} is not a valid NAME (A-Z, 0-9, _)")
        return 1
    secrets_file = getattr(settings, "secrets_file", None)
    if not secrets_file:
        out("secrets set: [install] secrets_file is not set - point it at a "
            "KEY=value file in agentflow.toml")
        return 1
    path = Path(secrets_file)
    value = (reader or _read_value)()
    if not value:
        out("secrets set: empty value refused")
        return 1

    run = run or _default_run
    user = user or getpass.getuser()
    now = now or datetime.now(timezone.utc)
    exists = path.exists()
    try:
        raw = path.read_bytes() if exists else b""
    except OSError as exc:
        out(f"secrets set: cannot read {path}: {exc}")
        return 1
    nl = (b"\r\n" if b"\r\n" in raw else
          b"\n" if exists else
          b"\r\n" if os.name == "nt" else b"\n")

    # ACL capture first: a failed /save must abort before any secret byte is
    # copied, or the replace cannot restore the file's permissions.
    acl_save, acl_ok = _capture_acl(path, run) if exists else (None, True)
    if not acl_ok:
        out("error: icacls /save failed - refusing to write; the file's ACL "
            "could not be captured")
        return 1
    backup = None
    if exists:
        backup = _backup_path(path, now)
        if _write_secured(backup, raw, run, user) != 0:
            out("error: cannot tighten the backup file - refusing to write "
                "a secret under loose perms")
            return 1
    mode = path.stat().st_mode & 0o777 if exists and os.name != "nt" else 0

    new_raw, matched = _replace_named_line(raw, name, value, nl)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        if _write_secured(tmp, new_raw, run, user) != 0:
            out("error: cannot tighten the swap file - refusing to write a "
                "secret under loose perms")
            return 1
        os.replace(tmp, path)
    except OSError as exc:
        out(f"secrets set: write failed: {exc}")         # paths only - OSError
        return 1                                       # never carries bytes
    finally:
        try:
            tmp.unlink()                               # a partial tmp holds
        except OSError:                                # secret bytes: gone
            pass

    rc = _apply_acl(path, save=acl_save, mode=mode, run=run,
                    new_file=not exists, user=user)
    _prune_backups(path)
    if acl_save is not None:
        try:
            acl_save.unlink()
        except OSError:
            pass
    if len(matched) > 1:
        out(f"warning: {name} appears on lines {matched}; only line "
            f"{matched[0]} was replaced")
    _audit(settings, name, len(value), backup.name if backup else "", out,
           parent_namer)
    if rc != 0:
        out(f"error: ACL restore failed - {backup or path} left in place; "
            "verify the file is not world-readable")
        return 1
    out(f"set {name} (len {len(value)})")
    return 0


def check_secret(settings, name: str, *, env=None, out=print) -> int:
    """`agentflow secrets check <NAME>` - presence+length, then the env line by
    sha256 comparison. Never prints a value."""
    env = os.environ if env is None else env
    secrets_file = getattr(settings, "secrets_file", None)
    value, _ = read_secret_ex(secrets_file, name) if secrets_file else (None, 0)
    if value is None:
        out(f"{name}: absent")
    else:
        out(f"{name}: present (len {len(value)})")
    ev = env.get(name)
    if ev is None:
        out("env: unset")
    elif value is not None and hashlib.sha256(ev.encode()).digest() == \
            hashlib.sha256(value.encode()).digest():
        out("env: set (same as file)")
    else:
        out("env: set (differs from file)")
    return 0


def shadowed_keys(settings, env, names) -> list[str]:
    """KEY_VARS names whose env value differs from the secrets_file value - the
    env wins at every client's resolution order, so the file edit looks dead
    (2026-10-03 GEMINI_API_KEY). Compared by sha256; nothing returns a value.
    Missing/unreadable file is not a warning."""
    path = getattr(settings, "secrets_file", None)
    if not path:
        return []
    out = []
    for name in names:
        ev = env.get(name)
        if not ev:
            continue
        fv, _ = read_secret_ex(path, name)
        if not fv:
            continue
        if hashlib.sha256(ev.encode()).digest() != \
                hashlib.sha256(fv.encode()).digest():
            out.append(name)
    return out
