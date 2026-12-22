"""`agentflow defender fix`: fake seams only - no real PowerShell, Defender,
UAC prompt, Add-/Remove-MpPreference or terminal is ever touched here."""
import base64
import json
import re
from datetime import datetime
from types import SimpleNamespace

import pytest

from agentflow_loop import defender_check, defender_fix, defender_paths

NOW = datetime(2026, 10, 14, 9, 0).astimezone()
WS, WT = r"C:\GitHub", r"C:\GitHub\.worktrees"
LOCAL, ROAM = r"C:\U\AppData\Local", r"C:\U\AppData\Roaming"
UV = LOCAL + r"\uv\cache"
PS = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
STATE = LOCAL + r"\AFState"
EXTRAS = [LOCAL + r"\AgentFlow", LOCAL + r"\DevinHarness", ROAM + r"\uv\python"]
ENV = {"LOCALAPPDATA": LOCAL, "APPDATA": ROAM, "USERPROFILE": r"C:\U",
       "SYSTEMROOT": r"C:\Windows", "PROGRAMFILES": r"C:\Program Files",
       "PROGRAMDATA": r"C:\ProgramData"}


def _settings(tmp_path, workspace=WS):
    return SimpleNamespace(workspace=workspace, state_dir=tmp_path / "state")


def _make(tmp_path, monkeypatch, excluded=(), admin=True, platform="win32",
          ps_out=None, existing=None, add_rc=0, tty=True, dispatched="",
          answer=True, realpath=None, env=None):
    monkeypatch.setattr(defender_check, "_targets", lambda s, se: [
        ("workspace", WS), ("worktrees", WT), ("uv-cache", UV), ("state", STATE)])
    state = {"excl": list(excluded), "adds": [], "removes": [], "elevated": [],
             "ps": [], "confirms": 0, "expects": []}
    present = set(EXTRAS) if existing is None else set(existing)
    envmap = {**ENV, "AGENTFLOW_DISPATCHED": dispatched, **(env or {})}
    rp = {k.lower(): v for k, v in (realpath or {}).items()}

    def run_ps(cmd, timeout=15):
        state["ps"].append(cmd)
        if ps_out is not None:
            return ps_out
        return json.dumps({"ExclusionPath": state["excl"] or None,
                           "ExclusionProcess": ["secret.exe"]})

    def add(path):
        state["adds"].append(path)
        if add_rc == 0:
            state["excl"].append(path)
        return add_rc, "boom" if add_rc else ""

    def rem(path):
        state["removes"].append(path)
        state["excl"] = [e for e in state["excl"] if e != path]
        return 0, ""

    def elevated(argv):
        state["elevated"].append(argv)
        return 0

    def confirm(prompt, expect=None):
        state["confirms"] += 1
        state["expects"].append(expect)
        return answer

    s = SimpleNamespace(
        platform=lambda: platform, run_powershell=run_ps, is_admin=lambda: admin,
        now=lambda: NOW, add_exclusion=add, remove_exclusion=rem, run_elevated=elevated,
        user=lambda: "robert", exists=lambda p: p in present,
        env=lambda k: envmap.get(k, ""), realpath=lambda p: rp.get(p.lower(), p),
        is_tty=lambda: tty, confirm=confirm, uv_cache_dir=lambda: UV,
        powershell=lambda: PS)
    return s, state


def _audit(tmp_path):
    f = tmp_path / "state" / "defender-fix.jsonl"
    return [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines()]


def _decoded(argv):
    outer = argv[-1]
    enc = outer.split("'-EncodedCommand','")[1].split("'")[0]
    return outer, base64.b64decode(enc).decode("utf-16-le")


def _blob_paths(inner):
    """The paths the elevated script would decode (what it would act on)."""
    blob = re.search(r"FromBase64String\('([A-Za-z0-9+/=]*)'\)", inner).group(1)
    return base64.b64decode(blob).decode("utf-8").split("\n")


_AST_PARSER = r"""
$e = $null; $t = $null
$ast = [System.Management.Automation.Language.Parser]::ParseInput($env:DFX_SCRIPT, [ref]$t, [ref]$e)
@{ errors = @($e | ForEach-Object { $_.Message })
   statements = @($ast.EndBlock.Statements | ForEach-Object { $_.GetType().Name })
   commands = @($ast.FindAll({ $args[0] -is [System.Management.Automation.Language.CommandAst] }, $true) |
                ForEach-Object { $_.GetCommandName() })
   strings = @($ast.FindAll({ $args[0] -is [System.Management.Automation.Language.StringConstantExpressionAst] }, $true) |
               ForEach-Object { $_.Value }) } | ConvertTo-Json -Compress
"""


def _ast(script):
    """PARSE-ONLY via the PowerShell language parser: nothing is executed."""
    import os
    import shutil
    import subprocess
    if not shutil.which("powershell"):
        pytest.fail("powershell not available - the callers are marked "
                    "windows_only, so reaching _ast off Windows is a mark bug")
    enc = base64.b64encode(_AST_PARSER.encode("utf-16-le")).decode("ascii")
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                        "-EncodedCommand", enc], capture_output=True, text=True,
                       timeout=60, env={**os.environ, "DFX_SCRIPT": script})
    if r.returncode != 0 or not r.stdout.strip():
        pytest.fail(f"powershell parser unavailable: {r.stderr[:200]}")
    return json.loads(r.stdout)


FIXED_STATEMENTS = ["AssignmentStatementAst", "AssignmentStatementAst",
                    "ForEachStatementAst", "ForEachStatementAst", "PipelineAst"]


# --- dry run -----------------------------------------------------------------

def test_dry_run_lists_only_missing_with_undo(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV])
    lines, rc = defender_fix.fix(_settings(tmp_path), False, s)
    text = "\n".join(lines)
    assert rc == 0 and st["adds"] == [] and st["elevated"] == [] and st["confirms"] == 0
    for p in [STATE] + EXTRAS:
        assert f"Add-MpPreference -ExclusionPath '{p}'" in text
        assert f"Remove-MpPreference -ExclusionPath '{p}'" in text
    assert "Add-MpPreference -ExclusionPath '" + WS + "'" not in text
    assert "'" + UV + "'" not in text and "'" + WT + "'" not in text
    assert text.count("[extra") == 3          # the three extras are called out
    assert "dry run only" in text


def test_dry_run_unrestricted_even_dispatched_and_non_tty(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV], tty=False, dispatched="1")
    lines, rc = defender_fix.fix(_settings(tmp_path), False, s)
    assert rc == 0 and "would add" in "\n".join(lines)


def test_extras_skipped_when_dirs_absent(tmp_path, monkeypatch):
    s, _ = _make(tmp_path, monkeypatch, excluded=[WS, UV, STATE], existing=())
    lines, rc = defender_fix.fix(_settings(tmp_path), False, s)
    assert rc == 0 and "nothing to add" in "\n".join(lines)


def test_unreadable_dry_run_says_coverage_unknown(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, admin=False, ps_out='{"ExclusionPath": null}')
    lines, rc = defender_fix.fix(_settings(tmp_path), False, s)
    text = "\n".join(lines)
    assert rc == 0 and "coverage is unknown" in text and "without admin" in text


def test_candidates_logs_instead_of_swallowing(tmp_path, monkeypatch, caplog):
    s, _ = _make(tmp_path, monkeypatch)
    s.exists = lambda p: (_ for _ in ()).throw(OSError("denied"))
    with caplog.at_level("WARNING"):
        defender_fix._candidates(_settings(tmp_path), s)
    assert "could not check" in caplog.text


# --- gates -------------------------------------------------------------------

@pytest.mark.parametrize("kw", [{"dispatched": "1"}, {"tty": False}])
@pytest.mark.parametrize("action", ["apply", "remove"])
def test_gate_refuses_and_never_reaches_changes(tmp_path, monkeypatch, kw, action):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS], admin=False, **kw)
    cfg = _settings(tmp_path)
    lines, rc = (defender_fix.fix(cfg, True, s) if action == "apply"
                 else defender_fix.remove(cfg, s))
    assert rc == 1 and "refused" in "\n".join(lines)
    assert st["elevated"] == [] and st["adds"] == [] and st["removes"] == []
    assert st["confirms"] == 0 and st["ps"] == []
    assert _audit(tmp_path)[-1]["mode"] == f"{action}-refused"


def test_confirmation_no_changes_nothing(tmp_path, monkeypatch):
    for admin in (True, False):
        s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV], admin=admin, answer=False)
        lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
        assert rc == 1 and st["confirms"] == 1 and "cancelled" in "\n".join(lines)
        assert st["adds"] == [] and st["elevated"] == []


def test_real_confirm_defaults_to_no(monkeypatch):
    for typed, want in (("", False), ("n", False), ("maybe", False),
                        ("y", True), ("YES", True)):
        monkeypatch.setattr("builtins.input", lambda p, t=typed: t)
        assert defender_fix._confirm("?") is want

    def eof(_):
        raise EOFError
    monkeypatch.setattr("builtins.input", eof)
    assert defender_fix._confirm("?") is False


def test_plan_printed_before_prompt(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV])
    said = []
    s.say = said.append
    defender_fix.fix(_settings(tmp_path), True, s)
    assert said and "will add" in said[0] and STATE in said[0]


# --- apply -------------------------------------------------------------------

def test_apply_admin_adds_once_per_missing_path(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV])
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    assert rc == 0 and st["elevated"] == [] and st["confirms"] == 1
    assert sorted(st["adds"]) == sorted([STATE] + EXTRAS)
    text = "\n".join(lines)
    assert "coverage after" in text and "MISSING" not in text.split("coverage after")[1]
    for p in st["adds"]:
        assert f"Remove-MpPreference -ExclusionPath '{p}'" in text
    row = _audit(tmp_path)[-1]
    assert row["mode"] == "apply" and sorted(row["added"]) == sorted(st["adds"])


@pytest.mark.windows_only(reason="the _ast lint needs a real powershell binary")
def test_apply_not_admin_relaunches_fixed_script_only(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS], admin=False)
    said = []
    s.say = said.append
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    assert st["adds"] == [] and st["confirms"] == 1
    (argv,) = st["elevated"]
    outer, inner = _decoded(argv)
    assert "Start-Process" in outer and "-Verb RunAs" in outer
    # a fixed template: no path text in the script source, only a base64 blob
    for p in [UV, STATE] + EXTRAS:
        assert p not in inner
    assert sorted(_blob_paths(inner)) == sorted([UV, STATE] + EXTRAS)
    assert "foreach ($p in $paths) { Add-MpPreference -ExclusionPath $p }" in inner
    ast = _ast(inner)
    assert ast["errors"] == [] and ast["statements"] == FIXED_STATEMENTS
    assert ast["commands"] == ["Add-MpPreference", "Get-MpPreference", "Read-Host",
                               "Out-Null"]
    # the plan shown before the prompt names exactly the paths in the script
    plan = said[0]
    for p in _blob_paths(inner):
        assert f"Add-MpPreference -ExclusionPath '{p}'" in plan
    assert _audit(tmp_path)[-1]["via"] == "uac"


EVIL = ["C:\\GitHub\\x\u2019; calc; \u2018y", "C:\\GitHub\\x\u2018; calc; \u2019y",
        "C:\\GitHub\\x\u201a; calc", "C:\\GitHub\\x\u201b; calc",
        "C:\\GitHub\\$(calc)", "C:\\GitHub\\a`nb", "C:\\GitHub\\a\nb;calc",
        "C:\\GitHub\\a; calc", "C:\\GitHub\\a'; calc; '", 'C:\\GitHub\\a"; calc; "',
        "C:\\GitHub\\a & calc", "C:\\GitHub\\a | calc", "C:\\GitHub\\{a}",
        "C:\\GitHub\\a,b", "C:\\GitHub\\%TEMP%", "C:\\GitHub\\caf\u00e9",
        "C:\\GitHub\\a\x07b", "C:\\GitHub\\a\u2013b"]


@pytest.mark.parametrize("path", EVIL)
def test_unsafe_path_text_is_rejected_everywhere(tmp_path, monkeypatch, path):
    s, roots = _roots(tmp_path, monkeypatch)
    assert defender_paths.validate(path, roots, s)[0] is None
    with pytest.raises(ValueError):
        defender_fix.elevated_script([path])
    # the direct (admin) path refuses before any subprocess is started
    assert defender_fix._ps("Add", path, 1)[0] == 1


@pytest.mark.windows_only(reason="the _ast lint needs a real powershell binary")
def test_script_is_fixed_template_even_if_validation_were_bypassed(monkeypatch):
    """Defence in depth: with the allowlist removed, evil path text still lands
    only in the base64 blob - the PowerShell AST has exactly the fixed
    statements and commands (parse-only, nothing executes)."""
    monkeypatch.setattr(defender_fix.dp, "SAFE_PATH", re.compile(r"(?s).*"))
    for verb, cmd in (("Add", "Add-MpPreference"), ("Remove", "Remove-MpPreference")):
        script = defender_fix.elevated_script(EVIL, verb)
        for p in EVIL:
            assert p not in script
        ast = _ast(script)
        assert ast["errors"] == [], ast["errors"]
        assert ast["statements"] == FIXED_STATEMENTS
        assert ast["commands"] == [cmd, "Get-MpPreference", "Read-Host", "Out-Null"]
        assert _blob_paths(script) == "\n".join(EVIL).split("\n")
        # the outer Start-Process command is fixed text plus base64 only
        outer = defender_fix.relaunch_argv(EVIL, verb, PS)[-1]
        oast = _ast(outer)
        assert oast["errors"] == [] and oast["commands"] == ["Start-Process"]


def test_smart_quotes_doubled_in_display_literal():
    for q in "'\u2018\u2019\u201a\u201b":
        assert defender_fix._q("a" + q + "b") == "'a" + q + q + "b'"


def test_elevated_command_contains_nothing_from_the_repo(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS], admin=False)
    defender_fix.fix(_settings(tmp_path), True, s)
    outer, inner = _decoded(st["elevated"][0])
    blob = (outer + inner).lower()
    for bad in (".venv", "agentflow_loop", "-m agentflow", "agentflow_config",
                "python.exe", "set-location", "cli.py", "uv run"):
        assert bad not in blob, bad


def test_uac_run_verified_by_parent_reread(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS], admin=False)

    def child(argv):
        _, inner = _decoded(argv)
        st["excl"].extend(_blob_paths(inner))
        return 0
    s.run_elevated = child
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    row = _audit(tmp_path)[-1]
    assert rc == 0 and row["via"] == "uac" and row["added"] and not row["failed"]


def test_uac_run_unverifiable_does_not_claim_added(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, admin=False, ps_out='{"ExclusionPath": null}')
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    row = _audit(tmp_path)[-1]
    assert rc == 0 and row["added"] == [] and row["requested"] and "unverified" in row["note"]


def test_declined_uac_changes_nothing(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS], admin=False)
    s.run_elevated = lambda argv: 1
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    assert rc == 1 and st["adds"] == [] and "nothing changed" in "\n".join(lines)


def test_not_admin_nothing_missing_skips_uac(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV, STATE] + EXTRAS, admin=False)
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    assert rc == 0 and st["elevated"] == [] and st["confirms"] == 0


def test_second_run_is_idempotent(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV])
    defender_fix.fix(_settings(tmp_path), True, s)
    n = len(st["adds"])
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    assert rc == 0 and len(st["adds"]) == n and st["confirms"] == 1
    assert "nothing to add" in "\n".join(lines)


def test_defender_unavailable_fails_soft(tmp_path, monkeypatch):
    for out in ("", "not json {{"):
        s, st = _make(tmp_path, monkeypatch, ps_out=out, admin=False)
        lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
        assert rc == 0 and st["adds"] == [] and st["elevated"] == []
        assert "no changes made" in "\n".join(lines)
    s, st = _make(tmp_path, monkeypatch, platform="linux")
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    assert rc == 0 and st["adds"] == [] and st["ps"] == []


def test_add_failure_reports_and_exits_nonzero(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV], add_rc=1)
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    assert rc == 1 and "FAILED" in "\n".join(lines)
    last = _audit(tmp_path)[-1]
    assert last["failed"] and last["added"] == []


def test_audit_line_written_every_run(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV])
    defender_fix.fix(_settings(tmp_path), False, s)
    defender_fix.fix(_settings(tmp_path), True, s)
    rows = _audit(tmp_path)
    assert [r["mode"] for r in rows] == ["dry-run", "apply"]
    assert rows[0]["added"] == [] and rows[0]["user"] == "robert" and rows[0]["ts"]
    assert sorted(rows[1]["added"]) == sorted(st["adds"]) and rows[1]["admin"] is True


def test_only_path_exclusions_ever_emitted(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[])
    lines, _ = defender_fix.fix(_settings(tmp_path), False, s)
    defender_fix.fix(_settings(tmp_path), True, s)
    blob = " ".join(st["ps"] + lines + [defender_fix.elevated_script(st["adds"])])
    for bad in ("-ExclusionProcess", "-ExclusionExtension", "Set-MpPreference",
                "DisableRealtimeMonitoring", "HKLM", "secret.exe"):
        assert bad not in blob
    assert st["adds"]


def test_quote_escaping():
    assert (defender_fix.add_command("C:\\it's")
            == "Add-MpPreference -ExclusionPath 'C:\\it''s'")
    assert (defender_fix.remove_command("C:\\it's")
            == "Remove-MpPreference -ExclusionPath 'C:\\it''s'")


# --- path validation ---------------------------------------------------------

def _roots(tmp_path, monkeypatch, realpath=None, workspace=WS):
    s, _ = _make(tmp_path, monkeypatch, realpath=realpath)
    return s, defender_paths.allowed_roots(_settings(tmp_path, workspace), s)


@pytest.mark.parametrize("path,fragment", [
    ("\\\\server\\share\\x", "UNC"),
    ("//server/share/x", "UNC"),
    ("relative\\dir", "relative"),
    ("C:\\GitHub\\*", "wildcard"),
    ("C:\\", "system root"),
    ("C:\\Windows", "system root"),
    ("C:\\Windows\\System32", "system root"),
    ("C:\\Program Files", "system root"),
    ("C:\\Program Files (x86)\\Foo", "system root"),
    ("C:\\ProgramData", "system root"),
    ("C:\\Users", "system root"),
    ("C:\\U", "system root"),                 # the user-profile root
    ("D:\\elsewhere", "not under"),
    (LOCAL, "system root"),                   # %LOCALAPPDATA% itself: too broad
    (ROAM, "system root"),
    ("C:\\U\\Desktop", "system root"), ("C:\\U\\Downloads", "system root"),
    ("C:\\U\\Documents", "system root"), ("C:\\U\\AppData", "system root"),
    (ROAM + "\\Microsoft\\Windows\\Start Menu\\Programs\\Startup", "system root"),
    ("C:\\GitHub\\a\\..\\b", "odd path component"),
    ("C:\\GitHub\\trailing. ", "odd path component"),
])
def test_validate_rejects(tmp_path, monkeypatch, path, fragment):
    s, roots = _roots(tmp_path, monkeypatch)
    resolved, why = defender_paths.validate(path, roots, s)
    assert resolved is None and fragment in why


@pytest.mark.parametrize("path", [WS, WT, UV, STATE, EXTRAS[0], EXTRAS[2],
                                  "\\\\?\\C:\\GitHub\\x"])
def test_validate_accepts(tmp_path, monkeypatch, path):
    s, roots = _roots(tmp_path, monkeypatch)
    resolved, why = defender_paths.validate(path, roots, s)
    assert resolved and not why


def test_validate_resolves_junctions_and_symlinks_first(tmp_path, monkeypatch):
    rp = {WS + "\\link": "C:\\Windows\\System32",
          WS + "\\unc": "\\\\server\\share",
          WS + "\\up": "C:\\",
          WS + "\\good": WS + "\\real"}
    s, roots = _roots(tmp_path, monkeypatch, realpath=rp)
    for bad in ("link", "unc", "up"):
        resolved, _ = defender_paths.validate(WS + "\\" + bad, roots, s)
        assert resolved is None, bad
    resolved, _ = defender_paths.validate(WS + "\\good", roots, s)
    assert resolved == WS + "\\real"
    # a junction pointing OUTSIDE the allowed roots is refused too
    s2, roots2 = _roots(tmp_path, monkeypatch, realpath={WS + "\\out": "D:\\other"})
    assert defender_paths.validate(WS + "\\out", roots2, s2)[0] is None


def test_misconfigured_workspace_is_never_proposed(tmp_path, monkeypatch):
    for bad_ws in ("C:\\Windows", "C:\\Users", "C:\\"):
        s, st = _make(tmp_path, monkeypatch, excluded=[UV, STATE] + EXTRAS)
        monkeypatch.setattr(defender_check, "_targets", lambda se, x, w=bad_ws: [
            ("workspace", w), ("uv-cache", UV), ("state", STATE)])
        lines, rc = defender_fix.fix(_settings(tmp_path, bad_ws), True, s)
        text = "\n".join(lines)
        assert st["adds"] == [] and st["elevated"] == [], bad_ws
        assert f"refused {bad_ws}" in text


# --- remove / undo -----------------------------------------------------------

def _seed_ledger(tmp_path, *rows):
    d = tmp_path / "state"
    d.mkdir(parents=True, exist_ok=True)
    with (d / "defender-fix.jsonl").open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps({"v": 1, "ts": "2026-10-14T09:00:00", **row}) + "\n")


def test_remove_only_paths_this_tool_added(tmp_path, monkeypatch):
    mine, theirs = EXTRAS[0], EXTRAS[1]
    s, st = _make(tmp_path, monkeypatch, excluded=[mine, theirs, WS])
    _seed_ledger(tmp_path, {"mode": "apply", "added": [mine]})
    lines, rc = defender_fix.remove(_settings(tmp_path), s)
    assert rc == 0 and st["removes"] == [mine] and st["confirms"] == 1
    assert theirs in st["excl"] and WS in st["excl"]
    assert f"Remove-MpPreference -ExclusionPath '{mine}'" in "\n".join(lines)
    row = _audit(tmp_path)[-1]
    assert row["mode"] == "remove" and row["removed"] == [mine]
    # second run: already gone, ledger net is empty
    lines, rc = defender_fix.remove(_settings(tmp_path), s)
    assert rc == 0 and "nothing to remove" in "\n".join(lines) and st["removes"] == [mine]


def test_remove_revalidates_poisoned_ledger(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=["C:\\Windows", "C:\\Users"])
    _seed_ledger(tmp_path, {"mode": "apply", "added": ["C:\\Windows", "C:\\Users"]})
    lines, rc = defender_fix.remove(_settings(tmp_path), s)
    assert st["removes"] == [] and st["elevated"] == [] and st["confirms"] == 0
    assert "refused" in "\n".join(lines)


@pytest.mark.windows_only(reason="the _ast lint needs a real powershell binary")
def test_remove_not_admin_uses_fixed_remove_script(tmp_path, monkeypatch):
    p = EXTRAS[0]
    s, st = _make(tmp_path, monkeypatch, excluded=[p], admin=False)
    _seed_ledger(tmp_path, {"mode": "apply", "added": [p]})
    defender_fix.remove(_settings(tmp_path), s)
    (argv,) = st["elevated"]
    outer, inner = _decoded(argv)
    assert "-Verb RunAs" in outer and _blob_paths(inner) == [p]
    assert "foreach ($p in $paths) { Remove-MpPreference -ExclusionPath $p }" in inner
    assert "Add-MpPreference" not in inner and st["removes"] == []
    assert _ast(inner)["commands"][0] == "Remove-MpPreference"


def test_remove_declined_confirmation(tmp_path, monkeypatch):
    p = EXTRAS[0]
    s, st = _make(tmp_path, monkeypatch, excluded=[p], answer=False)
    _seed_ledger(tmp_path, {"mode": "apply", "added": [p]})
    lines, rc = defender_fix.remove(_settings(tmp_path), s)
    assert rc == 1 and st["removes"] == [] and st["excl"] == [p]


def test_apply_then_remove_roundtrip(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV])
    defender_fix.fix(_settings(tmp_path), True, s)
    added = list(st["adds"])
    lines, rc = defender_fix.remove(_settings(tmp_path), s)
    assert rc == 0 and sorted(st["removes"]) == sorted(added)
    assert sorted(st["excl"]) == sorted([WS, UV])


# --- wiring ------------------------------------------------------------------

def test_command_registered_flags_and_dry_run_default():
    import argparse

    from agentflow_loop import cli
    from agentflow_loop.cli_commands import defender
    assert cli.COMMANDS[defender.NAME] == "defender"
    sub = argparse.ArgumentParser().add_subparsers(dest="cmd")
    defender.add_parser(sub)
    fix = sub.choices["defender"]._subparsers._group_actions[0].choices["fix"]
    ns = fix.parse_args([])
    assert ns.apply is False and ns.remove is False
    assert fix.parse_args(["--apply"]).apply is True
    assert fix.parse_args(["--remove"]).remove is True
    with pytest.raises(SystemExit):
        fix.parse_args(["--apply", "--remove"])


def test_doctor_fix_row_points_at_command_and_says_hot_paths():
    assert "agentflow defender fix" in defender_check.FIX_HINT


# --- B: unreadable placeholder, requested rows -------------------------------

NA = json.dumps({"ExclusionPath": "N/A: Must be an administrator to view exclusions"})


def test_na_placeholder_is_unreadable_not_an_exclusion(tmp_path, monkeypatch):
    assert defender_check.parse_exclusions(NA) == []
    s, st = _make(tmp_path, monkeypatch, admin=False, ps_out=NA)
    lines, rc = defender_fix.fix(_settings(tmp_path), False, s)
    text = "\n".join(lines)
    assert rc == 0 and "coverage is unknown" in text and "without admin" in text
    assert "N/A" not in text and "coverage before" not in text
    # the doctor row agrees: unknown, never NOT-excluded
    defender_check._LAST = {}
    res = defender_check.check(_settings(tmp_path), s)
    assert res["state"] == "unknown"


def test_uac_with_na_readback_marks_nothing_failed(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, admin=False, ps_out=NA)
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    row = _audit(tmp_path)[-1]
    assert rc == 0 and row["failed"] == [] and row["added"] == []
    assert row["requested"] and "unverified" in row["note"]


def test_remove_works_after_unverified_uac_run(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, admin=False, ps_out=NA)
    defender_fix.fix(_settings(tmp_path), True, s)
    requested = _audit(tmp_path)[-1]["requested"]
    assert requested
    # later, from an admin shell where exclusions are readable
    foreign = LOCAL + "\\Foreign"
    s2, st2 = _make(tmp_path, monkeypatch, excluded=requested + [foreign])
    said = []
    s2.say = said.append
    lines, rc = defender_fix.remove(_settings(tmp_path), s2)
    assert "requested - unverified; may have been excluded before this tool ran" \
        in said[0]
    assert rc == 0 and sorted(st2["removes"]) == sorted(requested)
    assert foreign in st2["excl"]
    assert st2["expects"] == ["REMOVE"]


def test_unverified_uac_remove_does_not_resurrect_paths(tmp_path, monkeypatch):
    p = EXTRAS[0]
    s, st = _make(tmp_path, monkeypatch, admin=False, ps_out=NA)
    _seed_ledger(tmp_path, {"mode": "apply", "added": [p]})
    defender_fix.remove(_settings(tmp_path), s)
    assert _audit(tmp_path)[-1]["requested"] == []


# --- C: console check, strong confirmation -----------------------------------

def test_console_attached_uses_getconsolemode():
    class K32:
        def __init__(self, ok):
            self.ok = ok

        def GetStdHandle(self, _id):
            return 7

        def GetConsoleMode(self, handle, ref):
            return 1 if self.ok else 0       # NUL / pipe: GetConsoleMode fails
    assert defender_fix._console_attached(0xFFFFFFF6, K32(True)) is True
    assert defender_fix._console_attached(0xFFFFFFF6, K32(False)) is False

    class NoHandle(K32):
        def GetStdHandle(self, _id):
            return 0
    assert defender_fix._console_attached(0xFFFFFFF6, NoHandle(True)) is False


def test_is_tty_false_when_no_console(monkeypatch):
    monkeypatch.setattr(defender_fix, "_console_attached", lambda h, k: False)
    assert defender_fix._is_tty() is False


def test_already_elevated_needs_typed_word_not_y(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV], admin=True)
    defender_fix.fix(_settings(tmp_path), True, s)
    assert st["expects"] == ["APPLY"]
    s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV], admin=False)
    defender_fix.fix(_settings(tmp_path), True, s)
    assert st["expects"] == [None]                      # UAC is the second factor


def test_real_confirm_with_expected_word(monkeypatch):
    for typed, want in (("y", False), ("yes", False), ("apply", False),
                        ("APPLY", True), ("  APPLY ", True)):
        monkeypatch.setattr("builtins.input", lambda p, t=typed: t)
        assert defender_fix._confirm("?", "APPLY") is want


def test_admin_wrong_word_changes_nothing(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV], admin=True, answer=False)
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    assert rc == 1 and st["adds"] == []


# --- D: uv cache and shell folders -------------------------------------------

def test_uv_cache_outside_allowed_roots_is_not_a_root(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch)
    s.uv_cache_dir = lambda: "C:\\Elsewhere\\uv"
    roots = defender_paths.allowed_roots(_settings(tmp_path), s)
    assert "C:\\Elsewhere\\uv" not in [r for r, _ in roots]
    assert defender_paths.validate("C:\\Elsewhere\\uv", roots, s)[0] is None
    s.uv_cache_dir = lambda: WS + "\\uvcache"          # under the workspace: fine
    roots = defender_paths.allowed_roots(_settings(tmp_path), s)
    assert WS + "\\uvcache" in [r for r, _ in roots]


@pytest.mark.parametrize("folder", ["C:\\U\\Desktop", "C:\\U\\Downloads",
                                    "C:\\U\\Documents", "C:\\U\\AppData", LOCAL, ROAM,
                                    ROAM + "\\Microsoft\\Windows\\Start Menu\\Programs\\Startup"])
def test_shell_folders_never_become_roots(tmp_path, monkeypatch, folder):
    s, st = _make(tmp_path, monkeypatch)
    s.uv_cache_dir = lambda: folder
    for ws, state_dir in ((folder, tmp_path / "state"), (WS, folder)):
        cfg = SimpleNamespace(workspace=ws, state_dir=state_dir)
        roots = defender_paths.allowed_roots(cfg, s)
        # (the strict %LOCALAPPDATA%/%APPDATA% roots allow only paths *below* them)
        assert (folder, False) not in roots
        assert defender_paths.validate(folder, defender_paths.allowed_roots(cfg, s), s)[0] is None


def test_workspace_under_documents_is_still_fine(tmp_path, monkeypatch):
    s, _ = _make(tmp_path, monkeypatch)
    cfg = SimpleNamespace(workspace="C:\\U\\Documents\\code", state_dir=tmp_path / "state")
    roots = defender_paths.allowed_roots(cfg, s)
    assert defender_paths.validate("C:\\U\\Documents\\code\\x", roots, s)[0]


# --- E: relaunch timeout, F: audit loss --------------------------------------

def test_relaunch_timeout_is_unknown_not_declined(tmp_path, monkeypatch):
    import subprocess
    s, st = _make(tmp_path, monkeypatch, excluded=[WS], admin=False)

    def slow(argv):
        raise subprocess.TimeoutExpired("powershell", 600)
    s.run_elevated = slow
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    text = "\n".join(lines)
    assert rc == 1 and "UNKNOWN" in text and "declined" not in text
    row = _audit(tmp_path)[-1]
    assert "timeout" in row["note"] and row["requested"] and row["via"] == "uac"


# --- round 3: absolute powershell, sanitising, caps ---------------------------

@pytest.mark.windows_only(reason="the _ast lint needs a real powershell binary")
def test_relaunch_uses_absolute_powershell_everywhere(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS], admin=False)
    defender_fix.fix(_settings(tmp_path), True, s)
    (argv,) = st["elevated"]
    assert argv[0] == PS and argv[0].lower().startswith("c:\\windows\\system32\\")
    outer, _ = _decoded(argv)
    file_path = re.search(r"-FilePath '([^']+)'", outer).group(1)
    assert file_path == PS and "-FilePath powershell" not in outer
    assert _ast(outer)["commands"] == ["Start-Process"]


def test_powershell_exe_is_absolute_under_systemroot(tmp_path, monkeypatch):
    root = tmp_path / "Win"
    exe = root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    monkeypatch.delenv("WINDIR", raising=False)
    monkeypatch.setenv("SystemRoot", str(root))
    assert defender_check.powershell_exe() == ""          # not there: refuse
    exe.parent.mkdir(parents=True)
    exe.write_text("x")
    got = defender_check.powershell_exe()
    assert got == str(exe) and __import__("os").path.isabs(got)


def test_missing_powershell_refuses_every_path(tmp_path, monkeypatch):
    with pytest.raises(FileNotFoundError):
        defender_fix.relaunch_argv([WS], "Add", "")
    monkeypatch.setattr(defender_check, "powershell_exe", lambda: "")
    assert defender_fix._ps("Add", WS, 1)[0] == 1
    with pytest.raises(FileNotFoundError):
        defender_check._run_powershell("Get-MpPreference")
    for admin in (True, False):
        s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV], admin=admin)
        s.powershell = lambda: ""
        lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
        assert rc == 1 and "refusing to launch a bare 'powershell'" in "\n".join(lines)
        assert st["confirms"] == 0 and st["adds"] == [] and st["elevated"] == []


def test_direct_add_runs_absolute_powershell(monkeypatch):
    seen = []
    monkeypatch.setattr(defender_check, "powershell_exe", lambda: PS)
    monkeypatch.setattr(defender_fix.subprocess, "run", lambda argv, **kw: seen.append(
        (argv, kw)) or SimpleNamespace(returncode=0, stderr=""))
    assert defender_fix._ps("Add", WS, 1) == (0, "")
    argv, kw = seen[0]
    assert argv[0] == PS and kw["env"]["DFX_PATH"] == WS


def test_printed_paths_and_reasons_are_sanitised(tmp_path, monkeypatch):
    esc = "C:\\GitHub\\a\x1b[2J\x1b[31m\nfake plan line"
    s, st = _make(tmp_path, monkeypatch, excluded=[])
    monkeypatch.setattr(defender_check, "_targets", lambda se, x: [
        ("workspace", esc), ("state", STATE)])
    lines, _ = defender_fix.fix(_settings(tmp_path), False, s)
    text = "\n".join(lines)
    assert "\x1b" not in text and "\r" not in text
    assert "\\x1b[2J" in text and "\\x0a" in text
    # the injected newline cannot start a line that looks like a plan line
    assert not any(line.startswith("fake plan line") for line in text.split("\n"))
    assert defender_paths.clean("é\x07") == "\\xe9\\x07"
    assert defender_paths.clean("\u2018") == "\\u2018"


def test_requested_entries_are_labelled_in_remove_plan(tmp_path, monkeypatch):
    p = EXTRAS[0]
    s, st = _make(tmp_path, monkeypatch, excluded=[p], admin=False, ps_out=NA)
    _seed_ledger(tmp_path, {"mode": "apply", "requested": [p]})
    said = []
    s.say = said.append
    lines, _ = defender_fix.remove(_settings(tmp_path), s)
    assert "requested - unverified; may have been excluded before" in said[0]
    assert "harmless" not in said[0]
    assert "took back" not in said[0] and "yours" in said[0]


def test_safe_path_rejects_trailing_newline():
    assert defender_paths.SAFE_PATH.match("C:\\GitHub\\x")
    assert not defender_paths.SAFE_PATH.match("C:\\GitHub\\x\n")
    with pytest.raises(ValueError):
        defender_fix.elevated_script(["C:\\GitHub\\x\n"])


def test_only_the_exact_na_placeholder_is_unreadable():
    real = ["C:\\Users\\Administrator\\proj", "D:\\n\\a"]
    assert defender_check.parse_exclusions(
        json.dumps({"ExclusionPath": real})) == real
    assert defender_check.parse_exclusions(
        json.dumps({"ExclusionPath": ["N/A: Must be an administrator"]})) == []
    assert defender_check.parse_exclusions(
        json.dumps({"ExclusionPath": ["n/a: anything"]})) == []
    # a path that merely mentions "administrator" is a real exclusion
    assert defender_check.parse_exclusions(
        json.dumps({"ExclusionPath": ["C:\\Administrator tools"]})) == [
        "C:\\Administrator tools"]


def test_oversized_command_is_split_into_several_elevated_runs():
    paths = [f"C:\\GitHub\\{'d' * 90}{i:03d}" for i in range(80)]
    batches = defender_fix.relaunch_batches(paths, "Add", PS)
    assert len(batches) > 1
    assert all(len(a[-1]) <= defender_fix.MAX_ARG_CHARS for a in batches)
    seen = []
    for argv in batches:
        seen += _blob_paths(_decoded(argv)[1])
    assert seen == paths                                   # nothing lost, in order
    # a normal-size set stays one run (one UAC prompt)
    assert len(defender_fix.relaunch_batches([WS, UV, STATE] + EXTRAS, "Add", PS)) == 1


def test_apply_with_many_paths_prompts_once_per_batch(tmp_path, monkeypatch):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS], admin=False)
    monkeypatch.setattr(defender_fix, "MAX_ARG_CHARS", 1500)
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    assert len(st["elevated"]) > 1 and "elevated runs" in "\n".join(lines)
    assert all(len(a[-1]) <= 1500 for a in st["elevated"])


def test_audit_write_failure_warns_on_stderr(tmp_path, monkeypatch, capsys):
    s, st = _make(tmp_path, monkeypatch, excluded=[WS, UV])
    monkeypatch.setattr(defender_fix.ledgers, "append", lambda *a, **k: None)
    lines, rc = defender_fix.fix(_settings(tmp_path), True, s)
    err = capsys.readouterr().err
    assert rc == 0 and "WARNING" in err and "audit line" in err
    assert STATE in err                         # what was changed, so it can be undone
    s = SimpleNamespace(platform=lambda: "win32", is_admin=lambda: True,
                        run_powershell=lambda c, t=15: json.dumps({"ExclusionPath": []}),
                        uv_cache_dir=lambda: UV)
    rows = defender_check.lines(SimpleNamespace(workspace=WS, state_dir=WS), s)
    assert "hot paths" not in rows[0][1] or "excluded" in rows[0][1]
