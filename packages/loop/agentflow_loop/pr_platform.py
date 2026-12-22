"""PR platform flags: which platform's green run is enough to merge a PR.

Robert, 2026-12-12: "we need to be able to flag PRS as Linux safe Windows safe or
both" - alongside his standing rule that a green Linux full run whose only skips
are `windows_only` tests may merge, with any Windows breakage fixed later on a
real Windows device.

A flag names where a green run is ENOUGH to merge:

- `linux`   - Linux safe: a green Linux run merges it; a Windows-only run does not
              (Linux-only scripts, cloud images, shell tooling Windows can't run).
- `windows` - Windows safe: a green Windows run merges it; a Linux run does not,
              because the change lives in code the Linux suite can't exercise
              (Win32 calls, PowerShell, scheduled tasks, `windows_only` tests).
- `both`    - either platform's green run merges it (platform-neutral change).

The flag lives on the PR, where every overseer and the merge gate can read it:
a `Platform-safe: linux|windows|both` line in the PR body, or the labels
`platform:linux-safe` / `platform:windows-safe` (both labels = `both`). A body
line wins over labels. An unflagged PR merges as it did before the flag existed
(any green run), and `suggest()` offers a flag from the diff for the author or a
reviewer to set - it is advice, never a hold on its own.
"""

from __future__ import annotations

import re
import sys

FLAGS = ("linux", "windows", "both")
LABELS = {"linux": "platform:linux-safe", "windows": "platform:windows-safe"}

#: One flag line: optional quote/list/bold dressing, `Platform-safe` (or
#: `Platform safe`), a colon, the value - all on ONE line (`[ \t]`, never `\s`,
#: so a value can never reach into the next line).
_LINE_RE = re.compile(r"^[ \t>*-]*[*_`]*[ \t]*platform[- ]safe[ \t]*[*_`]*[ \t]*:[ \t]*(.*?)[ \t]*$",
                      re.IGNORECASE)
_FENCE_RE = re.compile(r"^[ \t]*(```|~~~)")

#: Changed paths only a Windows box can run.
_WINDOWS_PATHS = ("*.ps1", "*.psm1", "*.bat", "*.cmd", "*.vbs", "*_winrm.py",
                  "*/windows/*")
#: Changed paths only a Linux box can run.
_LINUX_PATHS = ("*.sh", "*Dockerfile*", "infra/*", "*/ansible/*", "ansible/*",
                "*.tf", "*.service", "*/systemd/*")


def normalize(text: str | None) -> str | None:
    """`linux`, `windows`, `both` or None for any spelling a person writes:
    "Linux", "windows-safe", "`windows`.", "Linux and Windows", "both",
    "windows (Win32 calls)", "Linux only, not Windows"."""
    t = re.sub(r"\([^)]*\)", " ", str(text or "").lower())      # drop asides
    t = re.sub(r"\b(?:not|no|never)\s+(?:on\s+)?(linux|windows|win32|win)\b", " ", t)
    t = re.sub(r"[`*_.!;]", " ", t).strip()
    if not t:
        return None
    words = set(re.findall(r"[a-z0-9]+", t))
    if words & {"both", "all", "any", "either"}:
        return "both"
    has_l = "linux" in words
    has_w = bool(words & {"windows", "win", "win32"})
    if has_l and has_w:
        return "both"
    if has_l:
        return "linux"
    if has_w:
        return "windows"
    return None


def _flag_lines(body: str | None):
    """(index, line, flag-or-None) for every flag line outside code fences."""
    fenced = False
    for i, raw in enumerate(str(body or "").splitlines()):
        if _FENCE_RE.match(raw):
            fenced = not fenced
            continue
        if fenced:
            continue
        m = _LINE_RE.match(raw)
        if m:
            yield i, raw, normalize(m.group(1))


def from_labels(labels) -> str | None:
    names = set()
    for lab in labels or ():
        name = lab.get("name") if isinstance(lab, dict) else lab
        names.add(str(name or "").strip().lower())
    has_l, has_w = LABELS["linux"] in names, LABELS["windows"] in names
    if "platform:both-safe" in names or (has_l and has_w):
        return "both"
    return "linux" if has_l else "windows" if has_w else None


def from_body(body: str | None) -> str | None:
    """The last `Platform-safe:` line in the body that names a flag."""
    found = None
    for _i, _raw, flag in _flag_lines(body):
        if flag:
            found = flag
    return found


def flag_of(view: dict | None) -> str | None:
    """The PR's flag from a `gh pr view --json body,labels` view, or None."""
    view = view or {}
    return from_body(view.get("body")) or from_labels(view.get("labels"))


def _match(path: str, globs) -> bool:
    import fnmatch
    return any(fnmatch.fnmatch(path, g) for g in globs)


def suggest(files, diff: str | None = None) -> tuple[str, list[str]]:
    """A flag offered from the diff, with the reasons it rests on.

    Windows signals: a Windows-only path, an added Windows-API token, or an added
    `windows_only` mark. Linux signals: a Linux-only path. Neither: `both`.
    Both kinds at once: `windows` - the fleet's main boxes are Windows, and the
    Linux-only part is named in the reasons so a reviewer can split the PR."""
    from agentflow_loop.verify_cloud_paths import added_win_token
    norm = [str(f).strip().replace("\\", "/") for f in files or () if str(f).strip()]
    win = [f"Windows-only path {f}" for f in norm if _match(f, _WINDOWS_PATHS)]
    tok = added_win_token(diff)
    if tok:
        win.append(f"added Windows token ({tok})")
    if diff and re.search(r"^\+.*mark\.windows_only", diff, re.MULTILINE):
        win.append("adds a windows_only test")
    lin = [f"Linux-only path {f}" for f in norm if _match(f, _LINUX_PATHS)]
    if win:
        return "windows", win + lin
    if lin:
        return "linux", lin
    return "both", ["no platform-specific path or token in the diff"]


def platform_name(raw: str | None) -> str | None:
    """`linux` / `windows` for a sys.platform-style string, else None."""
    p = str(raw or "").lower()
    if p.startswith("linux"):
        return "linux"
    if p.startswith("win") or p == "nt":
        return "windows"
    return None


def run_platform(rep, local: str | None = None) -> str | None:
    """Which platform the merge evidence `rep` ran on: an explicit
    `rep.platform`, a ledger-cloud result (always a Linux peer), else this
    install's own platform - a fresh verify and a stored lane verdict both ran
    here. None only when the platform names neither Linux nor Windows."""
    explicit = platform_name(getattr(rep, "platform", None))
    if explicit:
        return explicit
    if getattr(rep, "evidence_tier", "") == "ledger-cloud":
        return "linux"
    # Everything else ran here: a fresh verify, or a stored lane verdict, which
    # only this install's own verify writes (evidence.record_verify).
    return platform_name(local if local is not None else sys.platform)


def gate(flag: str | None, ran_on: str | None) -> str | None:
    """The hold reason when a green run on `ran_on` is not enough for `flag`,
    else None. Unflagged, `both`, or an unknown run platform never hold."""
    if flag not in ("linux", "windows") or ran_on is None or ran_on == flag:
        return None
    want = "Windows" if flag == "windows" else "Linux"
    return (f"flagged {want} safe: needs a green {want} run "
            f"(this was a {ran_on.capitalize()} run)")


def merge_hold(view: dict | None, rep, local: str | None = None) -> str | None:
    """The merge gate's one call: hold reason for this PR and evidence, or None."""
    return gate(flag_of(view), run_platform(rep, local))


def body_with_flag(body: str | None, flag: str) -> str:
    """`body` with ONE `Platform-safe:` line set to `flag`: the first flag line
    outside a code fence is rewritten in place (even one that names no flag),
    later ones are removed, every other line and line ending is kept; with no
    flag line, one is appended on its own paragraph."""
    if flag not in FLAGS:
        raise ValueError(f"flag must be one of {', '.join(FLAGS)}")
    text = str(body or "")
    line = f"Platform-safe: {flag}"
    hits = [i for i, _raw, _f in _flag_lines(text)]
    if not hits:
        nl = "\r\n" if "\r\n" in text else "\n"
        return (text.rstrip("\r\n") + nl + nl if text.strip() else "") + line + nl
    parts = text.splitlines(keepends=True)
    out = []
    for i, part in enumerate(parts):
        if i == hits[0]:
            ending = part[len(part.rstrip("\r\n")):]
            out.append(line + ending)
        elif i not in hits:
            out.append(part)
    return "".join(out)


def pre_hold(view: dict | None, local: str | None = None) -> str | None:
    """The hold before a suite this install is about to run itself: the run's
    platform is already known, so a wrong-platform PR costs no suite."""
    return gate(flag_of(view), platform_name(local if local is not None else sys.platform))
