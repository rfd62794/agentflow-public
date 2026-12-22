"""The machine sampler's category map, Chrome parsing and privacy gate
(Machine_Sampler_Directive, part A of
docs/specs/2026-10-11-machine-resource-profile.md).

`scrub(raw)` is the SINGLE exit gate before a machine-samples row is
written: it whitelists the row's fields, so a hostile snapshot can carry
window titles, URLs, paths or command lines and none of it can reach the
ledger - only mapped exe base names and numbers survive. This module also
owns:

- CATEGORIES + DEFAULT_APPS: the shipped category map ([profile.apps]
  overrides it; game and harness membership are decided by the caller),
- chrome_flags(): the ONLY tokens ever taken from a command line - an
  allow-listed --type= value and the two automation markers as booleans,
- automation_pids(): the automation-ancestry rule - a headless or
  remote-debugging chrome root marks its whole descendant tree. The same
  rule PR #773's chrome_automation.automation_pids implements, re-written
  here as a tiny pure function so this work does not depend on that
  unmerged PR.

Everything here is pure: no IO, no clocks, no globals mutated.
"""

from __future__ import annotations

import re

#: The category vocabulary. `other` is the floor: an exe that maps to nothing
#: is counted there and its name is never stored.
CATEGORIES = ("game", "browser", "ide", "comms", "media", "harness", "other")

#: The shipped exe -> category map - lowercase base names, never paths.
#: `harness` is AgentFlow's own load (agent CLIs and their interpreters) so the
#: machine profile can separate our work from the user's.
DEFAULT_APPS = {
    "chrome.exe": "browser", "msedge.exe": "browser", "firefox.exe": "browser",
    "brave.exe": "browser", "opera.exe": "browser", "arc.exe": "browser",
    "vivaldi.exe": "browser", "chromium.exe": "browser",
    "code.exe": "ide", "cursor.exe": "ide", "windsurf.exe": "ide",
    "devenv.exe": "ide", "rider64.exe": "ide", "idea64.exe": "ide",
    "pycharm64.exe": "ide", "webstorm64.exe": "ide", "sublime_text.exe": "ide",
    "notepad++.exe": "ide", "zed.exe": "ide",
    "slack.exe": "comms", "teams.exe": "comms", "ms-teams.exe": "comms",
    "discord.exe": "comms", "telegram.exe": "comms", "signal.exe": "comms",
    "whatsapp.exe": "comms", "zoom.exe": "comms", "webex.exe": "comms",
    "spotify.exe": "media", "vlc.exe": "media", "obs64.exe": "media",
    "mpv.exe": "media", "musicbee.exe": "media", "itunes.exe": "media",
    "python.exe": "harness", "pythonw.exe": "harness", "python": "harness",
    "pythonw": "harness", "uv.exe": "harness", "uv": "harness",
    "node.exe": "harness", "node": "harness", "devin.exe": "harness",
    "devin": "harness", "claude.exe": "harness", "claude": "harness",
}

#: The only --type= values a Chrome command line may yield. Anything else is
#: not a role, it is just dropped like the rest of the line.
CHROME_TYPES = frozenset({"renderer", "gpu-process", "utility", "crashpad-handler"})

#: The two automation markers (headless / remote-debugging chrome is an
#: agent's, not the user's - it has no visible window by design).
_AUTOMATION_MARKERS = ("--headless", "--remote-debugging-")

_TYPE_RE = re.compile(r"--type=([a-z0-9-]+)")

#: What a storable app name may look like: an exe base name (chrome.exe,
#: node, Some.App_v2) - never a path, a URL, a title or a token. Whitespace,
#: slashes and colons disqualify it, and so does an overlong name.
_SAFE_APP_RE = re.compile(r"[a-z0-9][a-z0-9._+-]*", re.IGNORECASE)
_SAFE_APP_MAX = 48


def category(exe_base, *, overrides=None, game_names=(), is_game_path=False):
    """The group category for one lowercase exe base name. Order: the
    install's [profile.apps] override, then game (a [power] game_processes
    name or an exe path under [power] game_dirs - the path comparison happens
    in the caller's memory and is discarded), then the shipped map, then
    "other". An override value outside CATEGORIES is ignored, not stored."""
    name = str(exe_base or "").lower()
    cat = (overrides or {}).get(name)
    if cat in CATEGORIES:
        return cat
    if name in game_names or is_game_path:
        return "game"
    cat = DEFAULT_APPS.get(name)
    return cat if cat in CATEGORIES else "other"


def chrome_flags(cmdline) -> dict:
    """{"type": <allow-listed --type= value or None>, "automation": bool} -
    the ONLY data a Chrome command line may ever yield. The text itself is
    dropped by the caller the moment this returns."""
    text = str(cmdline or "").lower()
    match = _TYPE_RE.search(text)
    role = match.group(1) if match and match.group(1) in CHROME_TYPES else None
    return {"type": role,
            "automation": any(m in text for m in _AUTOMATION_MARKERS)}


def automation_pids(procs) -> set:
    """procs: {pid: (ppid, automation_bool)} for chrome.exe. Returns every
    pid that is an automation root or descends from one (renderer and GPU
    children usually do not repeat the flag - the ancestry rule covers them)."""
    roots = {p for p, (_pp, auto) in procs.items() if auto}
    found = set(roots)
    for pid in procs:
        seen, cur = set(), pid
        while cur in procs and cur not in seen:
            if cur in roots:
                found.add(pid)
                break
            seen.add(cur)
            cur = procs[cur][0]
    return found


def _num(value, digits=1) -> float:
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return 0.0


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _group(entry):
    """One group entry whittled to {app, cat, n, cpu, rss_mb}. The name
    survives only when the category is a real one AND the string looks like
    an exe base name; anything else becomes "other" - the rule that keeps a
    path, URL, title or unmapped exe name off the ledger."""
    if not isinstance(entry, dict):
        return None
    cat = entry.get("cat")
    cat = cat if cat in CATEGORIES else "other"
    app = entry.get("app")
    if cat != "other" and isinstance(app, str) \
            and len(app) <= _SAFE_APP_MAX and _SAFE_APP_RE.fullmatch(app):
        app = app.lower()
    else:
        app, cat = "other", "other"
    return {"app": app, "cat": cat, "n": _int(entry.get("n")),
            "cpu": _num(entry.get("cpu")), "rss_mb": _num(entry.get("rss_mb"))}


def scrub(raw) -> dict:
    """The cycle's in-memory intermediate -> the ledger row, through a strict
    field whitelist. This is the single exit gate before any write: keys not
    named here are dropped whatever they contain."""
    raw = raw if isinstance(raw, dict) else {}
    total = raw.get("total")
    total = total if isinstance(total, dict) else {}
    out = {"cycle_ms": _num(raw.get("cycle_ms")),
           "total": {"cpu": _num(total.get("cpu"))}}
    if total.get("ram_used_mb") is not None:
        out["total"]["ram_used_mb"] = _num(total.get("ram_used_mb"))
    if total.get("ram_free_mb") is not None:
        out["total"]["ram_free_mb"] = _num(total.get("ram_free_mb"))
    out["groups"] = [g for g in (_group(e) for e in raw.get("groups") or [])
                     if g is not None]
    chrome = raw.get("chrome")
    if isinstance(chrome, dict):
        block = {"browser": _int(chrome.get("browser")),
                 "child": _int(chrome.get("child")),
                 "gpu_proc": _int(chrome.get("gpu_proc"))}
        if chrome.get("windows") is not None:
            block["windows"] = _int(chrome.get("windows"))
        block["tab_proxy"] = _int(chrome.get("tab_proxy"))
        block["automation"] = _int(chrome.get("automation"))
        out["chrome"] = block
    gpu = raw.get("gpu")
    if isinstance(gpu, dict):
        out["gpu"] = {"util": _num(gpu.get("util")),
                      "vram_mb": _num(gpu.get("vram_mb"))}
    return out
