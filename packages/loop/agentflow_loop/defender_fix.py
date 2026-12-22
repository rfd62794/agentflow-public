"""`agentflow defender fix`: the opt-in FIXER that pairs with defender_check's
read-only doctor row.

Default is a DRY RUN: it lists the AgentFlow hot paths not yet under a
Microsoft Defender path exclusion and prints the exact `Add-MpPreference`
command per path, with the matching `Remove-MpPreference` undo. `--apply`
adds them, `--remove` takes back only what this tool recorded adding. Both
change Defender, so both are gated:

  * refused when AGENTFLOW_DISPATCHED is set (agents never change Defender)
    or when stdin/stdout is not a TTY;
  * after the printed plan, a typed y/N confirmation (default N);
  * not admin -> Windows' own UAC prompt via `Start-Process -Verb RunAs`; the
    UAC click is Robert's consent. Never bypassed, no stored credentials, no
    registry, never touches real-time protection, never a process exclusion.

The elevated child runs NO repo code: the unelevated parent validates the
paths (defender_paths.py) and hands powershell a fixed script of
Add-/Remove-MpPreference lines via -EncodedCommand. The parent then re-reads
the exclusions (best effort) and writes the audit line to
`<state_dir>/defender-fix.jsonl`. All side effects go through `seams`, so
tests never touch a real Defender.
"""
from __future__ import annotations

import base64
import getpass
import logging
import os
import subprocess
import sys
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

from agentflow_loop import defender_check as dc
from agentflow_loop import defender_paths as dp
from agentflow_loop import ledgers

log = logging.getLogger(__name__)

AUDIT_LEDGER = "defender-fix"
ADD_TIMEOUT = 60
RELAUNCH_TIMEOUT = 600
EXTRA_LABELS = ("agentflow-appdata", "devin-harness", "uv-python")
REQUESTED = "requested"        # ledger entry from an unverified UAC run
# Keep one elevated command line comfortably below Windows' limits (CreateProcess
# 32,767; ShellExecute is documented less clearly). More paths than fit are split
# into several elevated runs - each its own UAC prompt - never one oversized line.
MAX_ARG_CHARS = 6000
NO_POWERSHELL = ("Windows PowerShell not found at %SystemRoot%\\System32\\"
                 "WindowsPowerShell\\v1.0\\powershell.exe - refusing to launch a "
                 "bare 'powershell' that PATH or the cwd could shadow")


def _ps(verb: str, path: str, timeout: int):
    """Run one fixed Add-/Remove-MpPreference command. The path travels in an
    environment variable - it is never interpolated into script text."""
    if not dp.SAFE_PATH.match(str(path)):
        return 1, "refused: path outside the safe character set"
    exe = dc.powershell_exe()
    if not exe:
        return 1, "refused: " + NO_POWERSHELL
    r = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-Command",
         f"{verb}-MpPreference -ExclusionPath $env:DFX_PATH"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, stdin=subprocess.DEVNULL, creationflags=dc._NO_WINDOW,
        env={**os.environ, "DFX_PATH": str(path)})
    return r.returncode, (r.stderr or "").strip()


def _add_exclusion(path: str):
    return _ps("Add", path, ADD_TIMEOUT)


def _remove_exclusion(path: str):
    return _ps("Remove", path, ADD_TIMEOUT)


def _run_elevated(argv: list[str], timeout: int = RELAUNCH_TIMEOUT) -> int:
    """The default `run_elevated` seam. The UAC dialog is Windows' own;
    declining it makes Start-Process fail (rc != 0)."""
    r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout, stdin=subprocess.DEVNULL,
                       creationflags=dc._NO_WINDOW)
    return r.returncode


def _confirm(prompt: str, expect: str | None = None) -> bool:
    """y/N (default no) - or, with `expect`, the exact word typed."""
    try:
        typed = input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return False
    return typed == expect if expect else typed.lower() in ("y", "yes")


def _console_attached(handle_id: int, kernel32) -> bool:
    """True when the standard handle is a real console (GetConsoleMode works).
    isatty alone is True for the NUL device on Python 3.12."""
    import ctypes
    from ctypes import wintypes
    handle = kernel32.GetStdHandle(handle_id)
    mode = wintypes.DWORD()
    return bool(handle) and bool(kernel32.GetConsoleMode(handle, ctypes.byref(mode)))


def _is_tty() -> bool:
    try:
        if os.name == "nt":
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetStdHandle.restype = ctypes.c_void_p
            k32.GetStdHandle.argtypes = [ctypes.c_ulong]
            return (_console_attached(0xFFFFFFF6, k32)       # STD_INPUT_HANDLE  (-10)
                    and _console_attached(0xFFFFFFF5, k32))  # STD_OUTPUT_HANDLE (-11)
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:                                                # noqa: BLE001
        return False


def _seams() -> SimpleNamespace:
    return SimpleNamespace(
        **vars(dc._seams()),
        add_exclusion=_add_exclusion,
        remove_exclusion=_remove_exclusion,
        run_elevated=_run_elevated,
        powershell=dc.powershell_exe,
        user=lambda: getpass.getuser(),
        exists=lambda p: Path(p).exists(),
        env=lambda k: os.environ.get(k, ""),
        realpath=os.path.realpath,
        is_tty=_is_tty,
        confirm=_confirm,
        say=print,
    )


_SINGLE_QUOTES = "'‘’‚‛"      # PowerShell treats all four as '


def _q(text: str) -> str:
    """PowerShell single-quoted literal for DISPLAY only (the plan and undo
    lines): every quote PowerShell recognises is doubled. Nothing executed ever
    has path text interpolated into it - see elevated_script / _ps."""
    return "'" + "".join(c * 2 if c in _SINGLE_QUOTES else c for c in str(text)) + "'"


def add_command(path: str) -> str:
    """The only Defender-adding command here. Path exclusions only: there is no
    -ExclusionProcess/-ExclusionExtension anywhere in this module."""
    return f"Add-MpPreference -ExclusionPath {_q(path)}"


def remove_command(path: str) -> str:
    return f"Remove-MpPreference -ExclusionPath {_q(path)}"


def elevated_script(paths: list[str], verb: str = "Add") -> str:
    """The elevated child's script: a FIXED template whose only variable part is
    a base64 blob of the validated paths (newline-joined) that it decodes at
    run time. Path text is never interpolated into script source, so no quote
    or metacharacter in a path can add a statement. Statements: the decode, the
    split, one foreach of Add-/Remove-MpPreference, a presence read-back that
    echoes only our own paths, and a pause. No repo code/config/python/cwd."""
    if verb not in ("Add", "Remove"):
        raise ValueError(f"bad verb {verb!r}")
    for p in paths:
        if not dp.SAFE_PATH.match(str(p)):
            raise ValueError(f"unsafe path refused: {p!r}")
    blob = base64.b64encode("\n".join(paths).encode("utf-8")).decode("ascii")
    return "\n".join([
        f"$raw = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{blob}'))",
        "$paths = $raw.Split([char]10)",
        f"foreach ($p in $paths) {{ {verb}-MpPreference -ExclusionPath $p }}",
        "foreach ($p in $paths) { if ((Get-MpPreference).ExclusionPath -contains $p) "
        "{ \"present: $p\" } else { \"absent: $p\" } }",
        "Read-Host 'Done - press Enter to close' | Out-Null"])


def relaunch_argv(paths: list[str], verb: str = "Add", ps: str | None = None) -> list[str]:
    """argv that makes Windows show the UAC prompt and, if accepted, run the
    fixed script elevated (-EncodedCommand, so no quoting survives to be
    mangled). `ps` is the ONE absolute powershell.exe, used both as argv[0] and
    as Start-Process -FilePath (never the bare name). Start-Process
    -ErrorAction Stop: a declined UAC exits non-zero."""
    ps = dc.powershell_exe() if ps is None else ps
    if not ps:
        raise FileNotFoundError(NO_POWERSHELL)
    if not dp.SAFE_PATH.match(ps) or "'" in ps:
        raise ValueError(f"unsafe powershell path refused: {ps!r}")
    enc = base64.b64encode(elevated_script(paths, verb).encode("utf-16-le")).decode("ascii")
    outer = (f"Start-Process -FilePath {_q(ps)} -Verb RunAs -Wait -ErrorAction Stop "
             f"-ArgumentList '-NoProfile','-EncodedCommand','{enc}'")
    return [ps, "-NoProfile", "-NonInteractive", "-Command", outer]


def relaunch_batches(paths: list[str], verb: str = "Add",
                     ps: str | None = None) -> list[list[str]]:
    """One argv per elevated run: paths are packed greedily so no command line
    exceeds MAX_ARG_CHARS. Usually a single run (one UAC prompt)."""
    batches: list[list[str]] = []
    cur: list[str] = []
    for p in paths:
        trial = relaunch_argv(cur + [p], verb, ps)
        if cur and len(trial[-1]) > MAX_ARG_CHARS:
            batches.append(cur)
            cur = [p]
        else:
            cur.append(p)
    if cur:
        batches.append(cur)
    out = [relaunch_argv(b, verb, ps) for b in batches]
    if any(len(a[-1]) > MAX_ARG_CHARS for a in out):
        raise ValueError("a single path makes the elevated command line too long")
    return out


def _candidates(settings, s) -> list[tuple[str, str]]:
    """The four hot paths the doctor row checks, plus the per-user AgentFlow /
    DevinHarness / uv-python dirs when they exist on this machine."""
    out = list(dc._targets(settings, s))
    local, roaming = s.env("LOCALAPPDATA"), s.env("APPDATA")
    extras = []
    # Defender exclusions are Windows paths whatever host computes them: PureWindowsPath
    # joins with backslashes on any OS (a host Path would yield `C:\U/AgentFlow` on POSIX).
    if local:
        extras += [("agentflow-appdata", str(PureWindowsPath(local) / "AgentFlow")),
                   ("devin-harness", str(PureWindowsPath(local) / "DevinHarness"))]
    if roaming:
        extras.append(("uv-python", str(PureWindowsPath(roaming) / "uv" / "python")))
    for label, path in extras:
        try:
            if s.exists(path):
                out.append((label, path))
        except Exception:                                            # noqa: BLE001
            log.warning("defender fix: could not check %s", path, exc_info=True)
    return out


def _read(s):
    """(exclusions | None, kind, reason). kind: ok | unreadable | unavailable."""
    try:
        out = s.run_powershell(dc.QUERY_SCRIPT, dc.PS_TIMEOUT)
    except FileNotFoundError:
        return None, "unavailable", "powershell not found"
    except subprocess.TimeoutExpired:
        return None, "unavailable", "powershell timed out"
    except Exception as exc:                                         # noqa: BLE001
        return None, "unavailable", str(exc) or "powershell failed"
    if not out or not out.strip():
        return None, "unavailable", ("Defender cmdlets unavailable - Get-MpPreference "
                                     "gave no answer (third-party antivirus, or blocked)")
    try:
        ex = dc.parse_exclusions(out)
    except (ValueError, TypeError):
        return None, "unavailable", "Get-MpPreference answer unreadable"
    if not ex and not s.is_admin():
        return None, "unreadable", ("coverage is unknown: the current exclusions "
                                    "cannot be read without admin")
    return ex, "ok", ""


def _missing(cands, exclusions) -> list[tuple[str, str]]:
    """Candidates not covered, a candidate dropped when another missing one
    already contains it (add the topmost dir only)."""
    exclusions = exclusions or []
    todo = [(l, p) for l, p in cands if not dc._covered(p, exclusions)]
    out: list[tuple[str, str]] = []
    for label, path in sorted(todo, key=lambda lp: len(dc._norm(lp[1]))):
        if not dc._covered(path, [p for _, p in out]):
            out.append((label, path))
    return out


def _coverage(cands, exclusions) -> list[str]:
    return [f"{label}={'covered' if dc._covered(p, exclusions) else 'MISSING'}"
            for label, p in cands]


def _safe(fn, default):
    try:
        return fn()
    except Exception:                                                # noqa: BLE001
        return default


def _audit(settings, s, mode, state, planned, *, added=(), failed=(), removed=(),
           requested=(), via="", note="") -> None:
    row = ledgers.append(settings.state_dir, AUDIT_LEDGER, {
        "user": _safe(s.user, "unknown"), "admin": bool(_safe(s.is_admin, False)),
        "mode": mode, "state": state, "missing": list(planned), "added": list(added),
        "failed": list(failed), "removed": list(removed),
        "requested": list(requested), "via": via, "note": note}, now=s.now())
    if row is None:
        changed = list(added) + list(removed) + list(requested)
        print(f"defender fix: WARNING - the audit line could not be written to "
              f"{Path(settings.state_dir) / (AUDIT_LEDGER + '.jsonl')}; "
              + (f"paths touched or requested (undo with Remove-MpPreference): "
                 + ", ".join(changed) if changed else "no exclusion was changed"),
              file=sys.stderr)


def _gate(s) -> str:
    """Why a Defender-changing run must not proceed ('' = it may)."""
    flag = s.env("AGENTFLOW_DISPATCHED")
    if flag and flag != "0":
        return "refused: AGENTFLOW_DISPATCHED is set - agents never change Defender"
    if not s.is_tty():
        return ("refused: needs an interactive terminal (stdin and stdout must be a "
                "TTY) - run it yourself from a console")
    return ""


def _plan_lines(plan, verb: str, future: bool) -> list[str]:
    """plan = [(label, path)]. The exact paths, the commands, and the undo."""
    add = verb == "Add"
    head = ("will add" if future else "would add") if add else (
        "will remove" if future else "would remove")
    out = [f"  {head} {len(plan)} path exclusion(s):"]
    for label, p in plan:
        tag = (" [extra - beyond the doctor's 4 hot paths; confirm you want it]"
               if label in EXTRA_LABELS else "")
        if label == REQUESTED:
            tag = (" (requested - unverified; may have been excluded before this "
                   "tool ran)")
        out.append(f"    {'+' if add else '-'} {p}  ({label}){tag}")
    cmd, undo = (add_command, remove_command) if add else (remove_command, add_command)
    out.append("  commands:")
    out += [f"    {cmd(p)}" for _, p in plan]
    out.append("  undo with:" if add else "  re-add with:")
    out += [f"    {undo(p)}" for _, p in plan]
    return out


def _validated(missing, roots, s):
    plan, refused = [], []
    for label, path in missing:
        resolved, why = dp.validate(path, roots, s)
        if resolved is None:
            refused.append(f"  refused {dp.clean(path)}: {dp.clean(why)}")
        else:
            plan.append((label, resolved))
    return plan, refused


def _apply_changes(plan, verb, s, settings, kind, mode, lines, cands=None):
    """Confirm, then change Defender directly (admin) or via the UAC relaunch.
    Returns the exit code; appends to `lines`; writes the audit line."""
    paths = [p for _, p in plan]
    key = "added" if verb == "Add" else "removed"
    say = getattr(s, "say", None)
    if say:                       # show the plan BEFORE the y/N prompt
        say(os.linesep.join(lines))
        lines.clear()
    ps = _safe(s.powershell, "")
    if not ps:                    # never fall back to a bare, shadowable 'powershell'
        lines.append("  refused: " + NO_POWERSHELL)
        _audit(settings, s, mode, kind, paths, note=NO_POWERSHELL)
        return 1
    admin = bool(_safe(s.is_admin, False))
    if admin:
        # Already elevated: there is no UAC prompt to act as the consent, so the
        # typed word is the only barrier - make it deliberate, not a stray "y".
        word = "APPLY" if verb == "Add" else "REMOVE"
        ok = s.confirm(f"  This shell is ALREADY ELEVATED - no UAC prompt will follow. "
                       f"Type {word} to {'add' if verb == 'Add' else 'remove'} "
                       f"{len(paths)} exclusion(s): ", word)
    else:
        ok = s.confirm("  Proceed? [y/N] ")
    if not ok:
        lines.append("  cancelled - nothing changed")
        _audit(settings, s, mode, kind, paths, note="cancelled at confirmation")
        return 1
    done, failed, via, note = [], [], "direct", ""
    if admin:
        fn = s.add_exclusion if verb == "Add" else s.remove_exclusion
        for p in paths:
            try:
                rc, err = fn(p)
            except Exception as exc:                                 # noqa: BLE001
                rc, err = 1, str(exc)
            (done if rc == 0 else failed).append(p)
            lines.append(f"  {'ok' if rc == 0 else 'FAILED'}: {dp.clean(p)}"
                         + (f" ({dp.clean(err)})" if rc != 0 and err else ""))
    else:
        via = "uac"
        lines.append("  not elevated: Windows will now ask for elevation (UAC) to run "
                     "exactly the commands above - nothing else, no repo code. "
                     "Press Enter in the elevated window when it finishes "
                     f"(this waits up to {RELAUNCH_TIMEOUT // 60} minutes).")
        ran = 0
        try:
            batches = relaunch_batches(paths, verb, ps)
            if len(batches) > 1:
                lines.append(f"  {len(paths)} paths do not fit one command line: "
                             f"{len(batches)} elevated runs, one UAC prompt each")
            rc = 0
            for argv in batches:
                rc = s.run_elevated(argv)
                if rc != 0:
                    break
                ran += 1
        except subprocess.TimeoutExpired:
            lines.append("  the elevated window did not finish in time - result UNKNOWN "
                         "(it may still have applied); verify with "
                         "`agentflow defender fix` from an admin shell")
            _audit(settings, s, mode, kind, paths, via=via,
                   requested=paths if verb == "Add" else (),
                   note="timeout - unknown; verify")
            return 1
        except Exception as exc:                                     # noqa: BLE001
            rc, note = 1, str(exc)
        if rc != 0:
            lines.append("  elevation was declined or failed - "
                         + ("nothing changed" if not ran else
                            f"{ran} earlier elevated run(s) may have applied; verify"))
            _audit(settings, s, mode, kind, paths, via=via,
                   requested=paths if (ran and verb == "Add") else (),
                   note=note or "uac declined or failed")
            return 1
    after, akind, _ = _read(s)
    if via == "uac":
        if akind == "ok" and kind == "ok":
            for p in paths:
                ok = dc._covered(p, after) if verb == "Add" else not dc._covered(p, after)
                (done if ok else failed).append(p)
        else:
            note = ("unverified: the unelevated parent cannot read exclusions; "
                    "run `agentflow defender fix` from an admin shell to confirm")
            lines.append("  elevated run finished - " + note)
    if akind == "ok" and cands:
        lines.append("  coverage after:  " + ", ".join(_coverage(cands, after)))
    if done and verb == "Add":
        lines.append("  undo with: " + " ; ".join(remove_command(p) for p in done))
    _audit(settings, s, mode, kind, paths, via=via, note=note, failed=failed,
           requested=(paths if (verb == "Add" and via == "uac" and not done
                                and not failed) else ()),
           **{key: done})
    return 1 if failed else 0


def fix(settings, apply: bool = False, seams=None) -> tuple[list[str], int]:
    """(output lines, exit code). Dry run (default) is unrestricted. 0 for dry
    run, nothing-to-do and soft failures (not Windows / Defender unavailable);
    1 for a refused gate, a declined confirmation or UAC, or a failed add."""
    s = seams or _seams()
    mode = "apply" if apply else "dry-run"
    if apply:
        why = _gate(s)
        if why:
            _audit(settings, s, "apply-refused", "gate", [], note=why)
            return [f"defender fix: {why}"], 1
    if s.platform() != "win32":
        _audit(settings, s, mode, "not-windows", [])
        return ["defender fix: not Windows - nothing to do"], 0
    cands = _candidates(settings, s)
    exclusions, kind, reason = _read(s)
    if kind == "unavailable":
        _audit(settings, s, mode, "unavailable", [], note=reason)
        return [f"defender fix: {dp.clean(reason)}", "defender fix: no changes made"], 0
    roots = dp.allowed_roots(settings, s)
    plan, refused = _validated(_missing(cands, exclusions), roots, s)
    lines = [f"defender fix: {mode}"] + refused
    if kind == "unreadable":
        lines.append(f"  note: {reason}; listing every target - the exclusions "
                     "currently set are not shown")
    else:
        lines.append("  coverage before: " + ", ".join(_coverage(cands, exclusions)))
    if kind == "ok" and not plan and not refused:
        _audit(settings, s, mode, "ok", [])
        return lines + ["  nothing to add - all paths already excluded"], 0
    if not plan:
        _audit(settings, s, mode, kind, [], note="; ".join(refused))
        return lines + ["  nothing safe to add"], 0
    lines += _plan_lines(plan, "Add", future=apply)
    if not apply:
        _audit(settings, s, mode, kind, [p for _, p in plan])
        return lines + ["  dry run only. Re-run with --apply from an interactive "
                        "console: you will confirm y/N, then Windows shows a UAC "
                        "prompt if needed (your click is the consent)."], 0
    return lines, _apply_changes(plan, "Add", s, settings, kind, mode, lines, cands)


def _ledger_paths(settings) -> list[tuple[str, str]]:
    """(label, path) this tool recorded adding: ledger `added` (label
    "recorded") plus `requested` (an unverified UAC run, label REQUESTED; a
    verified `added` wins), minus later `removed`. The caller re-validates them
    and, when exclusions are readable, keeps only those still excluded."""
    rows, _bad = ledgers.read(settings.state_dir, AUDIT_LEDGER)
    net: dict[str, tuple[str, str]] = {}
    for row in rows:
        for p in row.get("added") or []:
            net[dc._norm(p)] = ("recorded", p)
        for p in row.get("requested") or []:
            if net.get(dc._norm(p), ("", ""))[0] != "recorded":
                net[dc._norm(p)] = (REQUESTED, p)
        for p in row.get("removed") or []:
            net.pop(dc._norm(p), None)
    return list(net.values())


def remove(settings, seams=None) -> tuple[list[str], int]:
    """`--remove`: take back only the paths this tool's ledger says it added.
    Same gates as --apply; every path is re-validated (the ledger is a file)."""
    s = seams or _seams()
    why = _gate(s)
    if why:
        _audit(settings, s, "remove-refused", "gate", [], note=why)
        return [f"defender fix: {why}"], 1
    if s.platform() != "win32":
        _audit(settings, s, "remove", "not-windows", [])
        return ["defender fix: not Windows - nothing to do"], 0
    try:
        recorded = _ledger_paths(settings)
    except Exception as exc:                                         # noqa: BLE001
        _audit(settings, s, "remove", "ledger", [], note=str(exc))
        return [f"defender fix: cannot read the audit ledger ({dp.clean(exc)}) "
                "- nothing removed"], 1
    exclusions, kind, reason = _read(s)
    if kind == "unavailable":
        _audit(settings, s, "remove", "unavailable", [], note=reason)
        return [f"defender fix: {dp.clean(reason)}", "defender fix: no changes made"], 0
    roots = dp.allowed_roots(settings, s)
    plan, refused = _validated(recorded, roots, s)
    if kind == "ok":
        have = {dc._norm(e) for e in exclusions}
        plan = [(l, p) for l, p in plan if dc._norm(p) in have]
    lines = ["defender fix: remove (only paths this tool recorded adding)"] + refused
    if kind == "unreadable":
        lines.append(f"  note: {reason}; whether each path is still excluded cannot be "
                     "checked here. Entries marked 'requested' come from an unverified "
                     "UAC run and may have been excluded before this tool ran - "
                     "removing those would take back an exclusion that was yours")
    elif any(l == REQUESTED for l, _ in plan):
        lines.append("  note: entries marked 'requested' come from an unverified UAC run "
                     "and may have been excluded before this tool ran")
    if not plan:
        _audit(settings, s, "remove", kind, [])
        return lines + ["  nothing to remove"], 0
    lines += _plan_lines(plan, "Remove", future=True)
    return lines, _apply_changes(plan, "Remove", s, settings, kind, "remove", lines)


def main(settings, apply: bool = False, remove_: bool = False, seams=None) -> int:
    lines, code = (remove(settings, seams) if remove_ else fix(settings, apply, seams))
    print("\n".join(lines))
    return code
