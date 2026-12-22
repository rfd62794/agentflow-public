"""Path validation for `agentflow defender fix`: what may ever become a
Microsoft Defender path exclusion.

A path is proposed only when, after `realpath` (junctions and symlinks
resolved first), it is an absolute drive-letter path made only of conservative
characters, is not a system root or user shell folder, and sits under one of
the roots this install owns: the workspace, the state dir, the uv cache, or
(strictly below) %LOCALAPPDATA% / %APPDATA%. Anything else is refused with a
reason and is never emitted.

Characters: ASCII letters, digits, space and `_ - . ( ) \\ /` only, after the
drive prefix. No quote of any kind (ASCII or typographic U+2018..U+201B), no
`$ ` ; & | < > { } , % ~`, no control characters, no non-ASCII at all - a
non-ASCII path is refused rather than reasoned about (the elevated script
never interpolates path text either, see defender_fix.elevated_script).
"""
from __future__ import annotations

import re

from agentflow_loop import defender_check as dc

DRIVE_ABS = re.compile(r"^[A-Za-z]:[\\/]")
# \Z, not $: `$` also matches before a trailing newline.
SAFE_PATH = re.compile(r"^[A-Za-z]:[\\/][A-Za-z0-9 _.()\\/-]*\Z")


def clean(text) -> str:
    """Printable-ASCII form of any text for terminal output: control characters
    (incl. ESC), newlines and non-ASCII become visible \\xNN / \\uNNNN escapes,
    so a hostile path or reason can never move the cursor, recolour or hide the
    plan lines around it."""
    return "".join(c if 32 <= ord(c) < 127 else
                   (f"\\x{ord(c):02x}" if ord(c) < 256 else f"\\u{ord(c):04x}")
                   for c in str(text))
# Drive-agnostic system roots: the drive root itself, C:\Users, ProgramData
# (equal only); Windows and both Program Files trees (equal or anything under).
_EQUAL_DENIED = (re.compile(r"[a-z]:"), re.compile(r"[a-z]:/users"),
                 re.compile(r"[a-z]:/programdata"))
_TREE_DENIED = (re.compile(r"[a-z]:/windows(/.*)?"),
                re.compile(r"[a-z]:/program files(/.*)?"),
                re.compile(r"[a-z]:/program files \(x86\)(/.*)?"))
# User-profile shell folders: refused when a root or a candidate EQUALS one
# (a workspace *under* Documents is fine; Documents itself is far too broad).
_PROFILE_SHELL = ("Desktop", "Downloads", "Documents", "Pictures", "Music", "Videos",
                  "AppData", "Favorites", "Contacts", "Links", "Saved Games",
                  "Searches", "OneDrive", "Start Menu")
_STARTUP = "/Microsoft/Windows/Start Menu/Programs/Startup"


def resolve(path, s) -> str:
    """realpath through the seam, with a `\\\\?\\X:` prefix stripped."""
    p = str(s.realpath(str(path)))
    if p.startswith("\\\\?\\") and DRIVE_ABS.match(p[4:]):
        p = p[4:]
    return p


def _denied_exact(s) -> set[str]:
    out = set()
    for key in ("SYSTEMROOT", "WINDIR", "PROGRAMFILES", "PROGRAMFILES(X86)",
                "PROGRAMDATA", "USERPROFILE", "PUBLIC", "LOCALAPPDATA", "APPDATA"):
        v = s.env(key)
        if v:
            out.add(dc._norm(resolve(v, s)))
    profile = s.env("USERPROFILE")
    if profile:
        out |= {dc._norm(resolve(profile, s)) + "/" + f.lower() for f in _PROFILE_SHELL}
    for key in ("APPDATA",):
        v = s.env(key)
        if v:
            out.add(dc._norm(resolve(v, s)) + _STARTUP.lower())
    local = s.env("LOCALAPPDATA")
    if local:
        out.add(dc._norm(resolve(local, s)) + "/temp")
    return out


def is_system_root(path: str, s) -> bool:
    """System roots and user shell folders (equal-only for the shell folders)."""
    n = dc._norm(path)
    if any(rx.fullmatch(n) for rx in _EQUAL_DENIED + _TREE_DENIED):
        return True
    return n in _denied_exact(s)


def _under(n: str, root: str, strict: bool) -> bool:
    r = dc._norm(root)
    return n.startswith(r + "/") or (not strict and n == r)


def allowed_roots(settings, s) -> list[tuple[str, bool]]:
    """(resolved root, strict). strict roots (%LOCALAPPDATA%, %APPDATA%) allow
    only paths strictly below them; the others also allow the root itself.
    A root that is itself a system root / shell folder (a misconfigured
    workspace) is dropped, and the uv cache is only a root when it sits under
    the workspace, %LOCALAPPDATA% or %APPDATA%."""
    def usable(raw):
        if not raw or not DRIVE_ABS.match(str(raw)):
            return None
        r = resolve(raw, s)
        if DRIVE_ABS.match(r) and SAFE_PATH.match(r) and not is_system_root(r, s):
            return r
        return None

    roots: list[tuple[str, bool]] = []
    ws = usable(getattr(settings, "workspace", ""))
    for r in (ws, usable(getattr(settings, "state_dir", ""))):
        if r:
            roots.append((r, False))
    # the strict roots themselves are denied by is_system_root (too broad as a
    # candidate) - resolve them directly for the "sits under" test
    strict = [(resolve(s.env(k), s), True) for k in ("LOCALAPPDATA", "APPDATA")
              if s.env(k) and DRIVE_ABS.match(s.env(k))]
    try:
        uv = s.uv_cache_dir()
    except Exception:                                                # noqa: BLE001
        uv = ""
    if uv and DRIVE_ABS.match(str(uv)):
        r = resolve(uv, s)
        n = dc._norm(r)
        if (DRIVE_ABS.match(r) and SAFE_PATH.match(r) and not is_system_root(r, s)
                and any(_under(n, root, st)
                        for root, st in strict + ([(ws, False)] if ws else []))):
            roots.append((r, False))
    return roots + strict


def _component_problem(resolved: str) -> str:
    for part in re.split(r"[\\/]", resolved)[1:]:
        if part in (".", "..") or part != part.rstrip(" ."):
            return f"has an odd path component ({clean(part)!r})"
    return ""


def validate(path, roots, s) -> tuple[str | None, str]:
    """(resolved path, "") when `path` may be excluded, else (None, reason)."""
    raw = str(path).strip()
    if raw.startswith("\\\\?\\") and DRIVE_ABS.match(raw[4:]):
        raw = raw[4:]
    if not DRIVE_ABS.match(raw):
        return None, "not an absolute drive-letter path (relative or UNC)"
    if any(ch in raw for ch in "*?"):
        return None, "contains a wildcard"
    if not SAFE_PATH.match(raw):
        return None, ("contains characters outside the safe set (ASCII letters, digits, "
                      "space, _ - . ( ) and separators; no quotes, $ ` ; & | or non-ASCII)")
    resolved = resolve(raw, s)
    if not DRIVE_ABS.match(resolved):
        return None, f"resolves to a non-drive path ({clean(resolved)})"
    if not SAFE_PATH.match(resolved):
        return None, "resolves to a path with characters outside the safe set"
    bad = _component_problem(resolved)
    if bad:
        return None, bad
    if is_system_root(resolved, s):
        return None, f"is or sits in a system root / user shell folder ({clean(resolved)})"
    n = dc._norm(resolved)
    for root, strict in roots:
        if _under(n, root, strict):
            return resolved, ""
    return None, "is not under the workspace, state dir, uv cache, LOCALAPPDATA or APPDATA"
