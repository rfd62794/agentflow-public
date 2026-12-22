import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_core.domain.queue_block import OVERSEER_ACTORS
from agentflow_loop import doctor, install_task
from agentflow_loop.accounts import AccountCheck
from agentflow_loop.doctor import commit_signing_check, live_checkout_checks
from agentflow_loop.doctor import antigravity_checks
# (the real functions - the autouse fixture stubs the module attributes for
# checks()/findings() callers; the signing tests below call them directly)


@pytest.fixture(autouse=True)
def no_real_process_listing(monkeypatch):
    """The queue-server, scheduled-task and live-checkout checks must never see
    the real machine: a live orphan server, a real disabled task or this
    checkout's own branch here would turn every all-green test red. Tests
    exercising the task check pass task_lister explicitly; the live-checkout
    tests below call live_checkout_checks directly with repos/git seams."""
    monkeypatch.setattr(doctor, "running_python_processes", lambda: [])
    monkeypatch.setattr(doctor, "_schtasks_csv", lambda: None)
    monkeypatch.setattr(doctor, "_pulse_task_info", lambda name: None)
    monkeypatch.setattr(doctor, "_enum_windows", lambda: [])
    monkeypatch.setattr(doctor, "_process_rows", lambda: [])
    monkeypatch.setattr(doctor, "_ps_task_priorities", lambda: "")
    from agentflow_loop import defender_check
    monkeypatch.setattr(defender_check, "lines",
                        lambda settings, seams=None: [])
    monkeypatch.setattr(doctor, "live_checkout_checks", lambda settings, **kw: [
        (True, "live checkout fixture: on main"),
        (True, "live checkout guard fixture: installed")])
    # The core-invariants rows read the same real-machine state (this checkout's
    # branch, the install venv, the hub) - stubbed here for the same reason;
    # test_core_invariants exercises the checks themselves through seams.
    from agentflow_loop import core_invariants_doctor
    monkeypatch.setattr(core_invariants_doctor, "doctor_checks",
                        lambda settings, **kw: [(True, "core invariants: fixture")])
    # The commit-signing probe runs a real signed commit in a temp repo - stub
    # it for checks()/findings() callers; the signing tests below call
    # commit_signing_check directly with a faked subprocess seam.
    monkeypatch.setattr(doctor, "commit_signing_check",
                        lambda *a, **kw: (True, "commit signing: fixture"))
    # autopilot_checks reads docs/autopilot/*.toml under REPO_ROOT - committed
    # grant records every checkout carries (personal-laptop + tower-b both
    # armed reads as "more than one setter" and fails every all-green row).
    # test_autopilot.py exercises the real function with repo=tmp_path.
    monkeypatch.setattr(doctor, "autopilot_checks",
                        lambda *a, **kw: [(True, "autopilot: fixture")])


@pytest.fixture(autouse=True)
def no_real_gemini_home(monkeypatch, tmp_path):
    """The antigravity checks read ~/.gemini; every checks()/findings() caller
    here gets a pinned home that holds a signed-in OAuth cache, so the real
    machine's sign-in state never turns an all-green test red (cleanroom review
    A, 2026-09-28: 6 fails on a box without ~/.gemini). A caller passing its own
    home keeps it."""
    pinned = tmp_path / "pinned-home"
    (pinned / ".gemini").mkdir(parents=True)
    (pinned / ".gemini" / "oauth_creds.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        doctor, "antigravity_checks",
        lambda settings, which=None, home=None: antigravity_checks(
            settings, which=which, home=home or pinned))


def s(tmp_path, protected=("Here",), name="tower-b"):
    ws = tmp_path / "ws"
    for p in protected:
        (ws / p).mkdir(parents=True)
    # A healthy install's project-scope Claude settings carry the merged beat
    # allowlist (`agentflow setup` writes it) - keeps the all-green rows honest.
    from agentflow_loop import setup                     # not at module top: pytest xunit name
    claude = ws / ".claude"
    claude.mkdir(parents=True, exist_ok=True)
    (claude / "settings.json").write_text(
        json.dumps({"permissions": {"allow": setup.beat_allowlist_rules()}}),
        encoding="utf-8")
    return SimpleNamespace(workspace=ws, state_dir=tmp_path / "state", protected=frozenset(protected),
                           name=name, tick_minutes=30, dispatch_logs=tmp_path / "state" / "dispatch_logs")


def registration(st, root=None, dispatch_log_dir=None):
    """The `mcpServers.directive-queue` object `~/.claude.json` holds for this install."""
    from agentflow_loop.config import REPO_ROOT
    return {
        "command": f"{root or REPO_ROOT}\\.venv\\Scripts\\python.exe",
        "args": ["-m", "directive_queue_mcp.server"],
        "env": {"DQ_ACTOR": "robert-claude",
                "DISPATCH_LOG_DIR": str(dispatch_log_dir if dispatch_log_dir is not None else st.dispatch_logs)},
    }


GREEN = lambda st: [AccountCheck(True, "claude", "x"), AccountCheck(True, "devin", "y")]


def _settings_file(tmp_path, command=None, raw=None):
    """A fake ~/.claude/settings.json: raw text verbatim, a cleanupPeriodDays-only
    file when command is None, else that plus a statusLine.command entry. The
    retention default is 'ok' so fixture callers never trip the transcript
    warning. Returned path is the statusline_settings_path seam."""
    path = tmp_path / "claude-settings.json"
    if raw is not None:
        path.write_text(raw, encoding="utf-8")
    elif command is None:
        path.write_text(json.dumps({"cleanupPeriodDays": 3650}), encoding="utf-8")
    else:
        path.write_text(json.dumps({"cleanupPeriodDays": 3650,
                                    "statusLine": {"type": "command",
                                                   "command": command}}),
                        encoding="utf-8")
    return path


def fresh_plan_usage(st, age_minutes=2):
    """One plan-usage.jsonl line in st.state_dir, `age_minutes` old."""
    st.state_dir.mkdir(parents=True, exist_ok=True)
    ts = (datetime.now().astimezone() - timedelta(minutes=age_minutes)).isoformat()
    (st.state_dir / "plan-usage.jsonl").write_text(json.dumps({
        "v": 1, "ts": ts, "session_id": "s", "model": "m",
        "five_hour": {"pct": 5, "resets_at": 1},
        "seven_day": {"pct": 54, "resets_at": 2}}) + "\n", encoding="utf-8")


def healthy_statusline(tmp_path, st):
    """A modern statusLine plus a fresh plan-usage.jsonl in st.state_dir,
    so doctor checks never read the real ~/.claude or the real state dir."""
    fresh_plan_usage(st)
    return _settings_file(tmp_path, "python -m agentflow_loop.cli statusline")


def test_all_green(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    assert all(ok for ok, _ in doctor.checks(
        st, mcp_registration=lambda: registration(st),
        statusline_settings_path=healthy_statusline(tmp_path, st)))


def test_doctor_protected_repo_check_only_when_listed(tmp_path, monkeypatch):
    """Opt-in only (2026-10-12): an empty [repos] protected produces no
    `protected repo ...` findings at all; a listed-but-missing repo fails."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path, protected=())
    rows = doctor.checks(
        st, mcp_registration=lambda: registration(st),
        statusline_settings_path=healthy_statusline(tmp_path, st))
    assert all(ok for ok, _ in rows)
    assert not any(msg.startswith("protected repo ") for _, msg in rows)
    st = s(tmp_path, protected=())
    st.protected = frozenset({"Gone"})
    rows = doctor.checks(
        st, mcp_registration=lambda: registration(st),
        statusline_settings_path=healthy_statusline(tmp_path, st))
    assert any(msg == "protected repo Gone: absent" and not ok for ok, msg in rows)


def test_missing_protected_repo_fails_on_the_tower_and_mcp_is_required(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path, protected=())
    st.protected = frozenset({"Gone"})
    results = {msg.split(":")[0]: ok for ok, msg in doctor.checks(
        st, mcp_registration=lambda: None, which=lambda c: "x",
        statusline_settings_path=healthy_statusline(tmp_path, st))}
    assert results["protected repo Gone"] is False
    assert results["mcp directive-queue"] is False


@pytest.mark.parametrize("name", ["personal-laptop", "towera"])
def test_missing_protected_repo_is_fine_off_the_tower(tmp_path, monkeypatch, name):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path, protected=(), name=name)
    st.protected = frozenset({"Gone"})
    assert all(ok for ok, _ in doctor.checks(
        st, mcp_registration=lambda: registration(st),
        statusline_settings_path=healthy_statusline(tmp_path, st)))


# --- "this session cannot mark Done" (Queue_Done_Path 3.3) -------------------

def _queue_toml(tmp_path, body):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(body, encoding="utf-8")
    return str(cfg)


def test_mark_done_row_is_ok_for_robert_at_the_keyboard(tmp_path):
    ok, msg = doctor.mark_done_check({"DQ_ACTOR": "robert-claude",
                                      "AGENTFLOW_CONFIG": _queue_toml(tmp_path, "")})
    assert ok and "robert-claude" in msg


def test_mark_done_row_is_ok_for_a_configured_delegate_with_the_opt_in(tmp_path):
    cfg = _queue_toml(tmp_path, '[queue]\ndelegate = true\ndelegates = ["claude-cleanroom-overseer"]\n')
    ok, msg = doctor.mark_done_check({"DQ_ACTOR": "claude-cleanroom-overseer",
                                      "AGENTFLOW_CONFIG": cfg})
    assert ok and "delegate" in msg


def test_mark_done_row_is_ok_for_a_built_in_overseer_with_the_opt_in(tmp_path):
    # claude, devin and agy overseers are one set (Robert 2026-12-01): no [queue]
    # delegates listing is needed, only the install's delegate = true opt-in
    cfg = _queue_toml(tmp_path, '[queue]\ndelegate = true\n')
    for actor in sorted(OVERSEER_ACTORS):
        ok, msg = doctor.mark_done_check({"DQ_ACTOR": actor, "AGENTFLOW_CONFIG": cfg})
        assert ok and "delegate" in msg, actor


@pytest.mark.parametrize("actor, body", [
    # a built-in overseer on an install that has not opted in
    ("claude-cleanroom-overseer",
     '[queue]\ndelegate = false\ndelegates = ["claude-cleanroom-overseer"]\n'),
    # opted in, but the session is neither built in nor listed
    ("claude-unlisted-overseer", '[queue]\ndelegate = true\n'),
])
def test_mark_done_row_warns_with_the_fix_otherwise(tmp_path, actor, body):
    assert actor not in OVERSEER_ACTORS or "delegate = false" in body
    reg = {"DQ_ACTOR": actor, "AGENTFLOW_CONFIG": _queue_toml(tmp_path, body),
           "DQ_TOKEN": "secret-token-value"}
    ok, msg = doctor.mark_done_check(reg)
    assert not ok
    assert "DQ_ACTOR=robert-claude" in msg and "[queue] delegates" in msg
    assert "secret-token-value" not in msg
    assert doctor.severity(ok, msg) == "warn"


def test_checks_carry_the_mark_done_row_for_the_registered_actor(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    monkeypatch.delenv("AGENTFLOW_CONFIG", raising=False)
    st = s(tmp_path)
    reg = registration(st)
    reg["env"]["DQ_ACTOR"] = "claude-tower-overseer"
    rows = [(ok, msg) for ok, msg in doctor.checks(
        st, mcp_registration=lambda: reg, which=lambda c: "x",
        statusline_settings_path=healthy_statusline(tmp_path, st))
        if msg.startswith("mcp directive-queue: mark Done")]
    assert len(rows) == 1 and rows[0][0] is False


def test_mark_done_row_names_a_human_listed_as_delegate(tmp_path):
    cfg = _queue_toml(tmp_path, '[queue]\ndelegate = true\ndelegates = ["robert-claude"]\n')
    ok, msg = doctor.mark_done_check({"DQ_ACTOR": "claude-cleanroom-overseer",
                                      "AGENTFLOW_CONFIG": cfg})
    assert not ok and "never be a human" in msg


def test_install_command_is_hidden_and_repeats(tmp_path):
    cmd = install_task.command(s(tmp_path), shim=True)
    assert "pythonw.exe" in cmd and "AgentFlow Tick" in cmd and "RepetitionInterval" in cmd
    assert "agentflow_loop.cli tick" in cmd


def test_overseer_terminal_command_builds_the_expected_action(tmp_path):
    st = s(tmp_path, name="tower-b")
    cmd = install_task.overseer_terminal_command(st, project_dir=tmp_path / "ws")
    assert "overseer_deck.cmd" in cmd
    assert "cmd.exe" in cmd
    assert "tower-b" in cmd
    assert str(tmp_path / "ws") in cmd


# --- cmd.exe as a seam ---------------------------------------------------------
# Two tests below run a generated cmd.exe command line and the real overseer deck
# .cmd, because a substring check cannot catch cmd's quoting class (the
# 2026-09-25 logon-task break). On Windows run_cmd is the real cmd.exe. Elsewhere
# it is a model of the documented cmd.exe rules those lines depend on, so the same
# assertions run on every platform: the `cmd /?` quote rule for /c, %VAR% /
# %~dp0 / %~1 expansion, quote-aware caret escapes, &/&&/|/|| splitting, `set` in
# both forms, `if [not] "a"=="b" (...) [else (...)]` (one-line and block),
# setlocal enabledelayedexpansion's !VAR!, echo and exit /b. A line the model
# does not know fails loudly (returncode 9009, cmd's own "not recognized").


def _cmd_split(text, seps=("&&", "||", "&", "|")):
    """Split on unquoted, uncareted separators; carets outside quotes escape the
    next character and are removed (cmd's phase 2), quotes are kept."""
    parts, cur, quoted, i = [], "", False, 0
    while i < len(text):
        ch = text[i]
        if ch == '"':
            quoted = not quoted
        elif ch == "^" and not quoted and i + 1 < len(text):
            cur += text[i + 1]
            i += 2
            continue
        elif not quoted and any(text.startswith(sep, i) for sep in seps):
            sep = next(sep for sep in seps if text.startswith(sep, i))
            parts.append(cur)
            cur, i = "", i + len(sep)
            continue
        cur += ch
        i += 1
    parts.append(cur)
    return parts


def _cmd_paren(text):
    """(inside, rest) for text starting at '(' - the matching unquoted ')'."""
    depth, quoted = 0, False
    for i, ch in enumerate(text):
        if ch == '"':
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
            if depth == 0:
                return text[1:i], text[i + 1:]
    raise ValueError(f"cmd model: unbalanced parentheses in {text!r}")


def _cmd_open_parens(text):
    """Unquoted '(' minus unquoted ')' - above 0, a block continues on the next line."""
    depth, quoted = 0, False
    for ch in text:
        if ch == '"':
            quoted = not quoted
        elif not quoted and ch in "()":
            depth += 1 if ch == "(" else -1
    return depth


class _CmdModel:
    def __init__(self, env, cwd):
        self.env = {k.upper(): v for k, v in env.items()}
        self.env.setdefault("CD", str(cwd))
        self.out, self.delayed, self.exit = [], False, None

    def expand(self, line, batch, args):
        """Phase 1: %% , %~dp0, %~1, %N, %VAR% (undefined is "" in a batch,
        left as typed on a command line)."""
        out, i = "", 0
        while i < len(line):
            if line[i] != "%":
                out += line[i]
                i += 1
                continue
            if line.startswith("%%", i):
                out, i = out + "%", i + 2
                continue
            rest = line[i + 1:]
            if batch is not None and rest.startswith("~dp0"):
                out, i = out + os.path.dirname(batch) + os.sep, i + 5
                continue
            if batch is not None and rest[:2] == "~1":
                out, i = out + (args[0].strip('"') if args else ""), i + 3
                continue
            if batch is not None and rest[:1].isdigit():
                n = int(rest[0])
                out, i = out + (str(batch) if n == 0 else (args[n - 1] if n <= len(args) else "")), i + 2
                continue
            end = line.find("%", i + 1)
            if end == -1:
                out, i = out + "%", i + 1
                continue
            name = line[i + 1:end]
            out += self.env.get(name.upper(), "" if batch is not None else f"%{name}%")
            i = end + 1
        return out

    def delayed_expand(self, text):
        if not self.delayed or "!" not in text:
            return text
        parts = text.split("!")
        out = parts[0]
        for k in range(1, len(parts) - 1, 2):
            out += self.env.get(parts[k].upper(), "") + parts[k + 1]
        if len(parts) % 2 == 0:
            out += "!" + parts[-1]
        return out

    def run_line(self, line, batch, args):
        """One logical line: phase-1 expansion, then its commands."""
        return self.run_cmds(self.expand(line, batch, args), batch, args)

    def run_cmds(self, text, batch, args):
        text = text.strip()
        if text.startswith("if "):
            return self.run_if(text, batch, args)
        for cmd in _cmd_split(text):
            code = self.run_one(cmd.strip(), batch, args)
            if self.exit is not None or code:
                return code
        return 0

    def run_if(self, text, batch, args):
        body = text[3:].lstrip()
        negate = body.startswith("not ")
        body = body[4:].lstrip() if negate else body
        left, _, body = body.partition("==")
        right, _, body = body.lstrip().partition(" ")
        hit = (left.strip() == right.strip()) != negate
        then, rest = _cmd_paren(body.lstrip())
        rest = rest.strip()
        other = _cmd_paren(rest[4:].lstrip())[0] if rest.startswith("else") else ""
        chosen = then if hit else other
        for line in chosen.splitlines() or [""]:
            code = self.run_cmds(line, batch, args) if line.strip() else 0
            if self.exit is not None:
                return self.exit
            if code:
                return code
        return 0

    def run_one(self, cmd, batch, args):
        cmd = cmd.lstrip("@")
        word, _, rest = cmd.partition(" ")
        low = word.lower()
        if not cmd or low == "rem":
            return 0
        if low == "echo":
            if rest.strip().lower() not in ("off", "on"):
                self.out.append(self.delayed_expand(rest))
            return 0
        if low == "setlocal":
            self.delayed = self.delayed or "enabledelayedexpansion" in rest.lower()
            return 0
        if low == "set":
            if rest.startswith('"'):
                rest = rest[1:rest.rfind('"')]
            name, _, value = rest.partition("=")
            self.env[name.upper()] = self.delayed_expand(value)
            return 0
        if low == "exit":
            parts = rest.split()
            self.exit = int(parts[1]) if parts[:1] == ["/b"] and len(parts) > 1 else 0
            return self.exit
        target, quoted, k = "", False, 0             # a command: run the batch file it names
        while k < len(cmd) and (quoted or cmd[k] not in " \t"):
            quoted = (not quoted) if cmd[k] == '"' else quoted
            target += cmd[k]
            k += 1
        path = target.replace('"', "")
        if not path.lower().endswith((".cmd", ".bat")) or not os.path.isfile(path):
            self.out.append(f"'{target}' is not recognized as an internal or external command")
            return 9009
        return self.run_batch(path, cmd[k:].split())

    def run_batch(self, path, args):
        lines = open(path, encoding="utf-8").read().replace("\r\n", "\n").split("\n")
        i = 0
        while i < len(lines):
            line = lines[i]
            while _cmd_open_parens(line) > 0 and i + 1 < len(lines):
                i += 1                                   # a block: up to its closing ')'
                line += "\n" + lines[i]
            code = self.run_line(line, path, args)
            if self.exit is not None:
                return self.exit
            i += 1
        return code if lines else 0


def run_cmd(command_line, env=None, cwd=None):
    """`cmd.exe <command_line>`: the real cmd.exe on Windows, the model elsewhere.
    Returns (returncode, stdout)."""
    if sys.platform == "win32":
        r = subprocess.run(f"cmd.exe {command_line}", capture_output=True, text=True,
                           env=env, cwd=cwd)
        return r.returncode, r.stdout
    model = _CmdModel(dict(os.environ if env is None else env), cwd or os.getcwd())
    switch, _, rest = command_line.strip().partition(" ")
    assert switch.lower() == "/c", f"cmd model only runs /c, got {command_line!r}"
    rest = rest.strip()
    if rest.startswith('"'):                     # cmd /? rule 2: strip the first and last quote
        last = rest.rfind('"')
        rest = rest[1:last] + rest[last + 1:]
    code = model.run_line(rest, None, [])
    return code, "".join(line + "\n" for line in model.out)



def test_overseer_terminal_trigger_is_logon_only_no_repetition(tmp_path):
    st = s(tmp_path)
    cmd = install_task.overseer_terminal_command(st, project_dir=tmp_path / "ws")
    assert "AtLogOn" in cmd
    assert "RepetitionInterval" not in cmd


def test_overseer_terminal_argument_launches_the_deck_under_real_cmd_exe(tmp_path, monkeypatch):
    # Regression (2026-09-25 review): the deck path once went out as \"<deck>\" - cmd.exe
    # has no \" escape, so the logon task died with '"\..." is not recognized'. Run the
    # generated -Argument through cmd.exe (real on Windows, the run_cmd model elsewhere)
    # against a probe .cmd; a substring check cannot catch this quoting class.
    monkeypatch.setattr(install_task, "REPO_ROOT", tmp_path)
    deck = tmp_path / "scripts" / "overseer_deck.cmd"
    deck.parent.mkdir(parents=True)
    deck.write_text("@echo off\r\necho PROBE_DECK_RAN\r\n", encoding="utf-8")
    cmd = install_task.overseer_terminal_command(s(tmp_path, name="tower-b"),
                                                 project_dir=tmp_path / "ws")
    argument = cmd.split("-Argument '")[1].split("'")[0]
    code, out = run_cmd(argument)
    assert code == 0, out
    assert "PROBE_DECK_RAN" in out


def test_loop_md_seed_is_written_when_absent_and_left_untouched_when_present(tmp_path):
    project_dir = tmp_path / "ws"
    project_dir.mkdir()
    dest = install_task._seed_loop_md(project_dir)
    assert dest == project_dir / ".claude" / "loop.md"
    assert dest.exists()
    seeded = dest.read_text(encoding="utf-8")
    assert "Overseer beat" in seeded
    dest.write_text("Robert's edited prompt", encoding="utf-8")
    install_task._seed_loop_md(project_dir)
    assert dest.read_text(encoding="utf-8") == "Robert's edited prompt"


def test_overseer_deck_cmd_delegates_to_the_layout_script():
    from agentflow_loop.config import REPO_ROOT
    deck = REPO_ROOT / "scripts" / "overseer_deck.cmd"
    text = deck.read_text(encoding="utf-8")
    assert "overseer_layout.ps1" in text
    assert "DEPRECATED" in text and "controller lease" in text
    assert "OVERSEER_PROJECT_DIR" in text and "OVERSEER_INSTALL_NAME" in text
    assert "/dry" in text and "-DryRun" in text
    layout = (REPO_ROOT / "scripts" / "overseer_layout.ps1").read_text(encoding="utf-8")
    assert "overseer_terminal.ps1" in layout
    assert "split-pane -V" in layout        # the `panes` layout keeps the legacy shape
    for name in ("side-by-side", "right-stack", "left-stack", "panes", "tabs"):
        assert name in layout


def test_overseer_layout_devin_pane_resumes_smart_from_the_checkout():
    """Devin_Beat_Skill_Directive: the Devin pane runs from the AgentFlow
    checkout (project skills + MCP config load) through the WP2 restart
    wrapper, which resumes with -c under smart permissions and falls back to
    a fresh smart session - never dangerous."""
    from agentflow_loop.config import REPO_ROOT
    text = (REPO_ROOT / "scripts" / "overseer_layout.ps1").read_text(encoding="utf-8")
    assert "devin_overseer_pane.ps1" in text
    assert '-d `"$RepoDir`" $devinRun' in text
    assert "cmd /k" not in text.replace("never a bare `cmd /k`", "")   # a dead cmd /k prompt is WP2's bug
    assert "dangerous" not in text


@pytest.mark.windows_only(reason="the deck delegates to Windows PowerShell")
def test_overseer_deck_dry_run_prints_the_devin_pane_line():
    """Run the real .cmd through cmd.exe with /dry (the panes layout, forced via
    OVERSEER_LAYOUT) - a substring check cannot catch the quoting class that broke the
    logon task on 2026-09-25. Nothing is launched and no layout file is written."""
    from agentflow_loop.config import REPO_ROOT
    deck = REPO_ROOT / "scripts" / "overseer_deck.cmd"
    env = dict(os.environ, OVERSEER_LAYOUT="panes", OVERSEER_INSTALL_NAME="probe")
    code, out = run_cmd(subprocess.list2cmdline(["/c", str(deck), "/dry"]), env=env)
    assert code == 0, out
    print("\n" + out.strip())
    assert "layout=panes" in out
    assert "devin_overseer_pane.ps1" in out
    assert f'-d "{REPO_ROOT}'.lower() in out.lower()
    assert "cmd /k" not in out
    assert "dangerous" not in out


@pytest.mark.windows_only(reason="needs Windows PowerShell")
def test_overseer_layout_rects_are_halves_and_quarters():
    from agentflow_loop.config import REPO_ROOT
    script = REPO_ROOT / "scripts" / "overseer_layout.ps1"
    expect = {
        "side-by-side": ("0,0,960,1040", "960,0,960,1040"),
        "right-stack": ("960,0,960,520", "960,520,960,520"),
        "left-stack": ("0,0,960,520", "0,520,960,520"),
    }
    for layout, (claude, devin) in expect.items():
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
             "-Layout", layout, "-DryRun", "-WorkArea", "0,0,1920,1040"],
            capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        c = claude.split(","); d = devin.split(",")
        assert f"claude rect: x={c[0]} y={c[1]} w={c[2]} h={c[3]}" in r.stdout
        assert f"devin rect:  x={d[0]} y={d[1]} w={d[2]} h={d[3]}" in r.stdout


def test_the_overseer_loop_skill_exists_and_paces_on_until_change():
    """Devin_Beat_Skill_Directive: .devin/skills/overseer-loop/SKILL.md - the
    self-refilling todo list paced by `agentflow wait --until-change`, pointing
    at docs/overseer_prompt.md instead of copying it."""
    from agentflow_loop.config import REPO_ROOT
    skill = REPO_ROOT / ".devin" / "skills" / "overseer-loop" / "SKILL.md"
    text = skill.read_text(encoding="utf-8")
    front_matter = text.split("---")[1]
    assert "name: overseer-loop" in front_matter
    assert "agentflow wait" in text and "--until-change" in text
    assert "docs/overseer_prompt.md" in text
    assert "dangerous" not in text


def test_the_claude_loop_skill_exists_and_is_what_the_claude_beats_load():
    """The Claude twin of the overseer-loop skill: .claude/skills/claude-loop/SKILL.md
    carries the beat contract (heartbeat, wake gate, digest, ack, cron re-arm), and
    the seed and the terminal resume prompt point at it instead of copying it."""
    from agentflow_loop.config import REPO_ROOT
    text = (REPO_ROOT / ".claude" / "skills" / "claude-loop" / "SKILL.md").read_text(encoding="utf-8")
    front_matter = text.split("---")[1]
    assert "name: claude-loop" in front_matter
    for needle in ("wake check", "beat-digest", "NOTHING NEW", "wake ack", "CronList",
                   "heartbeat", "agentflow merge <repo> <pr> --apply", "expected_status",
                   "docs/overseer_prompt.md", "persona show overseer"):
        assert needle in text, needle
    assert "dangerous" not in text
    seed = (REPO_ROOT / "docs" / "overseer" / "loop.seed.md").read_text(encoding="utf-8")
    assert ".claude/skills/claude-loop/SKILL.md" in seed
    deck = (REPO_ROOT / "scripts" / "overseer_terminal.ps1").read_text(encoding="utf-8")
    assert "/claude-loop" in deck


def test_a_server_running_other_code_fails(tmp_path, monkeypatch):
    # After the 2026-09-21 cutover the old registration pointed at DirectiveQueueMCP and still
    # passed a name-only check.
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    results = doctor.checks(st, mcp_registration=lambda: registration(st, root=r"C:\GitHub\DirectiveQueueMCP"),
                            which=lambda c: "x",
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    failed = [msg for ok, msg in results if not ok]
    assert len(failed) == 1 and "runs this install's code" in failed[0]


def test_a_server_writing_run_records_elsewhere_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    reg = registration(st, dispatch_log_dir=r"C:\elsewhere")
    assert not all(ok for ok, _ in doctor.checks(
        st, mcp_registration=lambda: reg, which=lambda c: "x",
        statusline_settings_path=healthy_statusline(tmp_path, st)))


def test_real_claude_json_is_read_when_no_override_given(tmp_path, monkeypatch):
    # `claude mcp get`'s text output on some CLI versions omits command/env entirely (just
    # Scope/Status) - the real source of truth is the stored user-scope config file itself.
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    (fake_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"directive-queue": registration(st)}}), encoding="utf-8")
    (fake_home / ".claude").mkdir()
    (fake_home / ".claude" / "settings.json").write_text(json.dumps(
        {"cleanupPeriodDays": 3650,
         "statusLine": {"type": "command",
                        "command": "python -m agentflow_loop.cli statusline"}}),
        encoding="utf-8")
    fresh_plan_usage(st)
    monkeypatch.setattr(doctor.Path, "home", lambda: fake_home)
    assert all(ok for ok, _ in doctor.checks(st))


def test_server_tasks_start_at_logon_and_never_time_out():
    for which, task, args in (("chat", "AgentFlow Chat", "chat serve"), ("web", "AgentFlow Web", "web"),
                              ("collective", "AgentFlow Collective", "collective-serve")):
        cmd = install_task.server_command(which, shim=True)
        assert task in cmd and f"agentflow_loop.cli {args}'" in cmd
        assert "AtLogOn" in cmd and "IgnoreNew" in cmd and "[TimeSpan]::Zero" in cmd


def test_the_pulse_task_repeats_every_minute(tmp_path):
    cmd = install_task.pulse_command(s(tmp_path), shim=True)
    assert "AgentFlow Pulse" in cmd and "agentflow_loop.cli pulse" in cmd
    assert "Minutes 1" in cmd and "IgnoreNew" in cmd


def queue_proc(install):
    """One running `directive_queue_mcp.server` from the given install's venv."""
    exe = f"{install}\\.venv\\Scripts\\python.exe"
    return (exe, f'"{exe}" -m directive_queue_mcp.server')


def test_multiple_queue_server_installs_warns(tmp_path, monkeypatch):
    """The hole-2 symptom (2026-09-21): a stale DirectiveQueueMCP-repo server serving
    beside this install's — dispatches land in whichever instance's log dir."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    procs = [queue_proc(r"C:\Github\AgentFlow"), queue_proc(r"C:\Github\DirectiveQueueMCP")]
    results = doctor.checks(st, mcp_registration=lambda: registration(st), process_lister=lambda: procs,
                            which=lambda c: "x",
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    failed = [msg for ok, msg in results if not ok]
    assert len(failed) == 1 and "multiple installs" in failed[0]


def test_one_queue_server_install_passes(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    procs = [queue_proc(r"C:\Github\AgentFlow"),
             (r"C:\Python312\python.exe", "python -m something.else")]
    results = doctor.checks(st, mcp_registration=lambda: registration(st), process_lister=lambda: procs,
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    assert all(ok for ok, _ in results)


def test_queue_server_installs_reports_none_when_the_list_is_unreadable():
    def boom():
        raise OSError("no powershell")
    assert doctor.queue_server_installs(boom) is None


def test_a_prose_hold_until_without_a_depends_on_row_warns(tmp_path, monkeypatch):
    """'HOLD until X merges' in prose is invisible to the gate — the scanner flags
    it so the doctor can push it toward a real `Depends on` row."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    repo = st.workspace / "R"
    (repo / ".git").mkdir(parents=True)
    directives = repo / "docs" / "directives"
    directives.mkdir(parents=True)
    (directives / "Held.md").write_text(
        "# Held\n\n> **HOLD until Other.md merges.**\n", encoding="utf-8")
    (directives / "Gated.md").write_text(
        "# Gated\n\n> HOLD until Other.md merges.\n\n<!-- queue:start -->\n## Queue\n\n"
        "| Field | Value |\n|---|---|\n| Status | Approved |\n| Depends on | Other.md |\n"
        "<!-- queue:end -->\n", encoding="utf-8")
    msgs = [msg for _, msg in doctor.checks(
        st, mcp_registration=lambda: registration(st),
        statusline_settings_path=healthy_statusline(tmp_path, st))]
    assert any("HOLD until" in m and "Held.md" in m for m in msgs)
    assert not any("Gated.md" in m for m in msgs if not m.startswith("directive lint:"))


def test_fastpath_checks_are_reported_and_can_fail(tmp_path, monkeypatch):
    """The probe's own `fastpath: peer` row is dropped - the peer row comes
    from peer_status_checks' structured fetch, and a peer outage is a warn,
    not a fail (install_task's gate exempts fastpath rows either way)."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            fastpath_checks=lambda st_: [(True, "fastpath: tailnet IPv4 100.0.0.1"),
                                                         (False, "fastpath: peer tower down")],
                            peer_checks=lambda st_: [(False, "fastpath: peer tower "
                                                          "fastpath_timeout - tailnet or the "
                                                          "peer's collective-serve is down")],
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    assert (True, "fastpath: tailnet IPv4 100.0.0.1") in results
    assert (False, "fastpath: peer tower down") not in results
    assert any(m == "fastpath: peer tower fastpath_timeout - tailnet or the peer's "
                    "collective-serve is down" and not ok for ok, m in results)


def test_an_unconfigured_install_reports_no_fastpath_lines(tmp_path, monkeypatch):
    """No [collective] fastpath keys at all -> the fast path is absent, not failing."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)                                   # no .collective attribute at all
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    msgs = [msg for _, msg in results if msg.startswith("fastpath:")]
    assert msgs == []


def test_a_missing_collective_task_is_a_fail_naming_install_task(tmp_path, monkeypatch):
    """Setup registers the Collective task on every install, so a missing one
    leaves this install dark to its peers - a fail with the exact fix. The row
    keeps the fastpath-prefixed wording install_task's gate exempts, so the fix
    itself can never be refused by the gate."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    csv_text = _tasks_csv(("AgentFlow Pulse", "Ready"), ("AgentFlow Web", "Ready"))
    found = doctor.findings(st, mcp_registration=lambda: registration(st),
                            which=lambda c: "x", task_lister=lambda: csv_text,
                            fastpath_checks=lambda s: [],
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    f = next(f for f in found if f.check_id == "task.collective.registered")
    assert f.severity == "fail"
    assert f.fix_hint == "run `agentflow install-task collective`"
    assert "install-task collective" in f.message
    assert doctor.exit_code(found) == 2


def test_a_registered_collective_task_is_green(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    csv_text = _tasks_csv(("AgentFlow Pulse", "Ready"), ("AgentFlow Web", "Ready"),
                          ("AgentFlow Collective", "Ready"))
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            which=lambda c: "x", task_lister=lambda: csv_text,
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    assert (True, 'scheduled task "AgentFlow Collective": ready') in results


def test_peer_status_checks_render_the_structured_errors(tmp_path, monkeypatch):
    """Doctor's `fastpath: peer` rows come from collective.peer_statuses - the
    same fetch swarm_status serves - so both surfaces use the same error words."""
    from agentflow_loop import collective
    st = s(tmp_path)
    st.collective = {"peers": [{"install": "tower-b"}]}
    entries = [{"install": "tower-b", "doc": None, "error": "no_status_published",
                "detail": collective.PEER_ERROR_HINTS["no_status_published"],
                "last_seen": "2026-09-28T07:04:00", "tried": ["fastpath", "git"],
                "fetched_at": "x"},
               {"install": "laptop-b", "doc": {"updated_at": "x"}, "error": "",
                "detail": "", "last_seen": "x", "tried": ["fastpath"], "fetched_at": "x"}]
    monkeypatch.setattr(collective, "peer_statuses", lambda s, now, **kw: entries)
    rows = doctor.peer_status_checks(st)
    assert rows == [(False, "fastpath: peer tower-b no_status_published - "
                            + collective.PEER_ERROR_HINTS["no_status_published"]),
                    (True, "fastpath: peer laptop-b answers")]


def test_peer_findings_are_warns_carrying_the_error_words_hint(tmp_path, monkeypatch):
    """A peer outage is a warn on this install, and the finding's fix hint is the
    error word's line: no_status_published names `agentflow install-task
    collective`, fastpath_timeout says the mail may still flow through a hub."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    st.collective = {"peers": [{"install": "a"}, {"install": "b"}, {"install": "c"}]}
    from agentflow_loop import collective
    entries = [
        {"install": "a", "error": "fastpath_timeout", "doc": None, "last_seen": None,
         "detail": collective.PEER_ERROR_HINTS["fastpath_timeout"], "fetched_at": "x"},
        {"install": "b", "error": "no_status_published", "doc": None, "last_seen": None,
         "detail": collective.PEER_ERROR_HINTS["no_status_published"], "fetched_at": "x"},
        {"install": "c", "error": "status_stale", "doc": {"updated_at": "old"},
         "last_seen": "old", "detail": collective.PEER_ERROR_HINTS["status_stale"],
         "fetched_at": "x"}]
    monkeypatch.setattr(collective, "peer_statuses", lambda s, now, **kw: entries)
    found = doctor.findings(st, mcp_registration=lambda: registration(st),
                            which=lambda c: "x", fastpath_checks=lambda s: [],
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    rows = {f.check_id: f for f in found if f.check_id.startswith("fastpath.")}
    assert [f.severity for f in rows.values()] == ["warn"] * 3
    hints = {f.check_id: f.fix_hint for f in rows.values()}
    assert "still flow through a hub" in hints["fastpath.1"]
    assert "install-task collective" in hints["fastpath.2"]
    assert "older than 3 publish beats" in hints["fastpath.3"]


# --- gaming checks (Gaming_Power_Mode_Directive) ---------------------------------


def test_gaming_checks_off_reports_just_the_toggle(tmp_path):
    """auto_gaming unset means the probe never runs - the doctor says off and
    reports no probe line, so a default install shows one row."""
    assert doctor.gaming_checks(s(tmp_path)) == [(True, "auto_gaming: off")]


def test_gaming_checks_on_reports_the_last_recorded_probe(tmp_path):
    """The probe line is the pulse's record in levels.json, never a live OS call."""
    st = s(tmp_path)
    st.power = {"auto_gaming": True}
    st.state_dir.mkdir(parents=True)
    assert doctor.gaming_checks(st) == [(True, "auto_gaming: on"),
                                        (True, "game probe: no reading yet")]
    (st.state_dir / "levels.json").write_text(json.dumps(
        {"game": {"active": True, "since": "2026-09-22T10:00:00",
                  "reason": "fullscreen (QUNS=3)"}}), encoding="utf-8")
    out = doctor.gaming_checks(st)
    assert out[0] == (True, "auto_gaming: on")
    assert "last active=True" in out[1][1] and "'fullscreen (QUNS=3)'" in out[1][1]
    # a corrupt or absent state file is "no reading", never an error
    (st.state_dir / "levels.json").write_text("{not json", encoding="utf-8")
    assert doctor.gaming_checks(st)[1] == (True, "game probe: no reading yet")


def test_a_gaming_checks_failure_is_swallowed_by_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    monkeypatch.setattr(doctor, "gaming_checks", lambda st_: 1 / 0)
    st = s(tmp_path)
    msgs = [m for _, m in doctor.checks(
        st, mcp_registration=lambda: registration(st),
        statusline_settings_path=healthy_statusline(tmp_path, st))]
    assert any(m.startswith("gaming: checks unreadable") for m in msgs)


def test_gaming_lines_get_their_own_check_ids_not_fastpath_numbers():
    """Without _RULES entries these messages would be classified fastpath.N and
    shift the real fastpath findings' ids - pinned so that never slips back."""
    # the lane's row has its own id, so it never takes (or shifts) a fastpath.N number
    for msg in ("opencode lane: disabled ([opencode.lane] enabled = false)",
                "opencode lane: enabled, PAUSED, rung 3",
                "opencode lane: checks unreadable (x)"):
        assert doctor._classify(msg, 7)[0] == "opencode_lane.status"
    assert doctor._classify("auto_gaming: off", 1)[0] == "gaming.auto_gaming"
    assert doctor._classify("game probe: no reading yet", 1)[0] == "gaming.probe"
    assert doctor._classify("gaming: checks unreadable (x)", 1)[0] == "gaming.checks"


# --- failover coordinator-lease rows (Overseer_Failover_Directive, spec 4.E) ---


def test_checks_includes_failover_doctor_rows(tmp_path, monkeypatch):
    """checks() appends failover.doctor_rows's own output, wrapped like every
    other check block - the saved beat state, never a live hub read."""
    from agentflow_loop import failover
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    monkeypatch.setattr(failover, "doctor_rows",
                        lambda st_: [(False, "coordinator lease: nowhere held by nobody / lapsed 9m")])
    st = s(tmp_path)
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    assert (False, "coordinator lease: nowhere held by nobody / lapsed 9m") in results


def test_failover_lines_get_their_own_check_ids_not_fastpath_numbers():
    """Same trap as the gaming lines: unrecognised messages classify as
    fastpath.N and would shift the real fastpath findings' ids."""
    assert doctor._classify("coordinator lease: x held by y / lapsed 0m", 1)[0] == \
        "failover.lease"
    assert doctor._classify("failover: checks unreadable (x)", 1)[0] == "failover.checks"


# --- the pulse task's own health (the 2026-09-25 freeze's fingerprints) -------


def test_schtasks_unreadable_skips_the_pulse_task_check(tmp_path):
    assert doctor.pulse_task_checks(s(tmp_path), task_info=lambda name: None) == \
        [(True, 'pulse task: schtasks unreadable - skipped')]


def test_two_already_running_refusals_in_a_row_warn(tmp_path):
    """One 0x800710E0 is a busy pulse; two in a row is a hung one holding the
    task against its next run. The streak persists in state_dir, so the second
    doctor run still sees it."""
    st = s(tmp_path)
    info = lambda name: {"status": "Ready", "last_result": "0x800710E0"}
    out = doctor.pulse_task_checks(st, task_info=info)
    assert out == [(True, 'pulse task: refused once ("instance already running") - watching')]
    out = doctor.pulse_task_checks(st, task_info=info)
    assert out[0][0] is False and "2 times in a row" in out[0][1]


def test_a_clean_last_result_clears_the_refusal_streak(tmp_path):
    st = s(tmp_path)
    refuse = lambda name: {"status": "Ready", "last_result": "0x800710E0"}
    doctor.pulse_task_checks(st, task_info=refuse)                       # streak 1
    out = doctor.pulse_task_checks(
        st, task_info=lambda name: {"status": "Ready", "last_result": "0"})
    assert out[0] == (True, "pulse task: last result 0")
    out = doctor.pulse_task_checks(st, task_info=refuse)
    assert out[0][0] is True                            # back to "watching", not a warn


def test_a_running_pulse_with_a_stale_levels_json_warns(tmp_path):
    st = s(tmp_path)
    st.state_dir.mkdir(parents=True)
    levels_json = st.state_dir / "levels.json"
    levels_json.write_text("{}", encoding="utf-8")
    old = datetime.now().timestamp() - 1200
    os.utime(levels_json, (old, old))
    out = doctor.pulse_task_checks(
        st, task_info=lambda name: {"status": "Running", "last_result": "0"})
    assert out[-1][0] is False and "levels.json is" in out[-1][1] and "hung pulse" in out[-1][1]


def test_a_running_pulse_with_no_levels_json_warns(tmp_path):
    st = s(tmp_path)
    st.state_dir.mkdir(parents=True)
    out = doctor.pulse_task_checks(
        st, task_info=lambda name: {"status": "Running", "last_result": "0"})
    assert out[-1] == (False, "pulse task: Running but levels.json is missing")


def test_a_running_pulse_with_a_fresh_levels_json_is_fine(tmp_path):
    st = s(tmp_path)
    st.state_dir.mkdir(parents=True)
    (st.state_dir / "levels.json").write_text("{}", encoding="utf-8")
    out = doctor.pulse_task_checks(
        st, task_info=lambda name: {"status": "Running", "last_result": "0"})
    assert all(ok for ok, _ in out)


def test_a_stale_levels_json_is_no_warn_when_the_task_is_not_running(tmp_path):
    st = s(tmp_path)
    st.state_dir.mkdir(parents=True)
    levels_json = st.state_dir / "levels.json"
    levels_json.write_text("{}", encoding="utf-8")
    old = datetime.now().timestamp() - 1200
    os.utime(levels_json, (old, old))
    out = doctor.pulse_task_checks(
        st, task_info=lambda name: {"status": "Ready", "last_result": "0"})
    assert all(ok for ok, _ in out)


def test_a_venv_launchers_child_is_the_same_install():
    procs = [(r"C:\Github\AgentFlow\.venv\Scripts\python.exe", "python -m directive_queue_mcp.server", 10, 1),
             (r"C:\Python312\python.exe", "python -m directive_queue_mcp.server", 11, 10)]
    assert doctor.queue_server_installs(lambda: procs) == [r"c:\github\agentflow"]
    stray = procs + [(r"C:\Github\DirectiveQueueMCP\.venv\Scripts\python.exe", "python -m directive_queue_mcp.server", 20, 1)]
    assert len(doctor.queue_server_installs(lambda: stray)) == 2


# --- stale queue-MCP servers (started before the newest packages/queue commit) ---


def server_proc(install, pid=10, parent=1):
    """A running `directive_queue_mcp.server` from the given install, with pids."""
    exe = f"{install}\\.venv\\Scripts\\python.exe"
    return (exe, f'"{exe}" -m directive_queue_mcp.server', pid, parent)


def test_queue_server_pids_maps_install_roots_to_pids():
    procs = [server_proc(r"C:\Github\AgentFlow", pid=10),
             (r"C:\Python312\python.exe", "python -m directive_queue_mcp.server", 11, 10)]
    assert doctor.queue_server_pids(lambda: procs) == {r"c:\github\agentflow": 10}


def test_queue_server_pids_is_none_when_the_list_is_unreadable():
    def boom():
        raise OSError("no powershell")
    assert doctor.queue_server_pids(boom) is None


def test_a_server_older_than_the_queue_head_commit_warns(tmp_path):
    procs = [server_proc(r"C:\Github\AgentFlow")]
    out = doctor.stale_queue_server_checks(
        s(tmp_path), lister=lambda: procs,
        proc_started=lambda pid: 1000.0, queue_head_at=2000)
    assert len(out) == 1 and out[0][0] is False
    assert "predates the newest packages/queue commit" in out[0][1]
    assert "reconnect the queue MCP (/mcp in Claude Code)" in out[0][1]
    assert "pid 10" in out[0][1] and r"c:\github\agentflow" in out[0][1]


# --- server code drift (Dispatch_Basetemp_SelfHeal_And_Server_Drift) ------------
# A queue MCP server keeps the modules it was spawned with; a merge landing after
# it started leaves it serving stale code (the 2026-09-26 cleanroom dispatch died
# on a pre-#302 basetemp this way). whoami reports code_commit (loaded at start)
# vs disk_head (now); doctor warns when the code paths differ between them -
# HEADs alone drift apart within minutes (queue status writes are commits).


def test_whoami_reports_code_commit_and_disk_head():
    from directive_queue_mcp import server
    out = server.whoami()
    # this suite runs from a real checkout, so both resolve to the same HEAD
    assert out["code_commit"] == out["disk_head"]
    assert len(out["code_commit"]) == 40


def test_whoami_code_commit_is_fixed_and_disk_head_is_fresh(monkeypatch):
    from directive_queue_mcp import server
    monkeypatch.setattr(server, "_CODE_COMMIT", "loaded-sha")
    heads = iter(["first-sha", "second-sha"])
    monkeypatch.setattr(server, "_repo_head", lambda: next(heads))
    first, second = server.whoami(), server.whoami()
    assert first["code_commit"] == second["code_commit"] == "loaded-sha"
    assert first["disk_head"] == "first-sha" and second["disk_head"] == "second-sha"


def test_whoami_reports_null_for_both_outside_a_worktree(monkeypatch):
    from directive_queue_mcp import server
    monkeypatch.setattr(server, "_CODE_COMMIT", None)
    monkeypatch.setattr(server, "_repo_head", lambda: None)
    out = server.whoami()
    assert out["code_commit"] is None and out["disk_head"] is None


def test_a_server_running_stale_code_warns():
    report = {"code_commit": "a" * 40, "disk_head": "b" * 40}
    out = doctor.queue_server_code_checks(whoami=lambda: report,
                                          code_differ=lambda a, b: True)
    assert len(out) == 1 and out[0][0] is False
    assert "running stale code" in out[0][1]
    assert "aaaaaaaaaa" in out[0][1] and "bbbbbbbbbb" in out[0][1]


def test_differing_heads_without_a_code_diff_say_nothing():
    """Whole-HEAD drift is constant (queue status writes commit on main) - a
    docs-only or unverifiable diff must never warn."""
    report = {"code_commit": "a" * 40, "disk_head": "b" * 40}
    assert doctor.queue_server_code_checks(
        whoami=lambda: report, code_differ=lambda a, b: False) == []
    assert doctor.queue_server_code_checks(
        whoami=lambda: report, code_differ=lambda a, b: None) == []


def test_heads_differing_only_under_docs_do_not_warn(tmp_path):
    """The 2026-09-26 review's false positive, end to end on a real repo: two
    commits differing only under docs/ are not stale code; one touching
    packages/ is."""
    repo = tmp_path / "repo"
    (repo / "docs" / "directives").mkdir(parents=True)
    (repo / "packages" / "queue").mkdir(parents=True)
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "packages" / "queue" / "x.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "docs" / "directives" / "D.md").write_text("# D\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "one")
    loaded = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "docs" / "directives" / "D.md").write_text("# D\n\nstatus write\n",
                                                      encoding="utf-8")
    _git(repo, "commit", "-q", "-a", "-m", "queue status write")
    disk = _git(repo, "rev-parse", "HEAD").strip()
    assert loaded != disk
    differ = lambda a, b: doctor._code_paths_differ(repo, a, b)
    assert doctor.queue_server_code_checks(
        whoami=lambda: {"code_commit": loaded, "disk_head": disk},
        code_differ=differ) == []
    (repo / "packages" / "queue" / "x.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-a", "-m", "code change")
    code_disk = _git(repo, "rev-parse", "HEAD").strip()
    out = doctor.queue_server_code_checks(
        whoami=lambda: {"code_commit": loaded, "disk_head": code_disk},
        code_differ=differ)
    assert len(out) == 1 and "running stale code" in out[0][1]


def test_equal_code_commits_pass_silently():
    assert doctor.queue_server_code_checks(
        whoami=lambda: {"code_commit": "a" * 40, "disk_head": "a" * 40}) == []
    # a server outside a git worktree reports null for both - nothing to compare
    assert doctor.queue_server_code_checks(
        whoami=lambda: {"code_commit": None, "disk_head": None}) == []
    assert doctor.queue_server_code_checks(whoami=lambda: {"error": "x"}) == []


def test_the_stale_code_message_classifies_as_a_warn():
    _, severity, _ = doctor._classify("queue MCP server is running stale code "
                                      "(loaded aaaaaaaaaa, disk at bbbbbbbbbb)", 1)
    assert severity == "warn"


# --- basetemp self-heal, run side (same directive) -------------------------------


def test_a_pinned_basetemp_is_created_at_configure_time(tmp_path):
    """A stale dispatcher pins --basetemp at a run-scoped dir nobody made; the
    root conftest creates it before any fixture can mkdir a sibling."""
    import conftest
    target = tmp_path / "run-scoped" / "pytest"
    conftest._ensure_basetemp(SimpleNamespace(option=SimpleNamespace(basetemp=str(target))))
    assert target.is_dir()


def test_basetemp_selfheal_leaves_an_existing_dir_and_no_pin_alone(tmp_path):
    import conftest
    existing = tmp_path / "here"
    existing.mkdir()
    conftest._ensure_basetemp(SimpleNamespace(option=SimpleNamespace(basetemp=str(existing))))
    assert existing.is_dir()
    conftest._ensure_basetemp(SimpleNamespace(option=SimpleNamespace(basetemp=None)))


def test_a_server_started_after_the_queue_head_commit_is_clean(tmp_path):
    procs = [server_proc(r"C:\Github\AgentFlow")]
    assert doctor.stale_queue_server_checks(
        s(tmp_path), lister=lambda: procs,
        proc_started=lambda pid: 3000.0, queue_head_at=2000) == []


def test_an_unreadable_start_time_is_clean_not_an_alarm(tmp_path):
    procs = [server_proc(r"C:\Github\AgentFlow")]
    assert doctor.stale_queue_server_checks(
        s(tmp_path), lister=lambda: procs,
        proc_started=lambda pid: None, queue_head_at=2000) == []


def test_no_queue_commit_timestamp_means_no_stale_check(tmp_path, monkeypatch):
    """An unreadable `git log -- packages/queue` is an unknown, not a warn."""
    monkeypatch.setattr(doctor, "_queue_head_timestamp", lambda root: None)
    procs = [server_proc(r"C:\Github\AgentFlow")]
    assert doctor.stale_queue_server_checks(
        s(tmp_path), lister=lambda: procs, proc_started=lambda pid: 1.0) == []


def test_the_stale_server_check_reports_a_warn_not_a_fail(tmp_path, monkeypatch):
    """Wired into checks() it surfaces as a warn-severity finding: the server is
    live, it just serves old code until the client reconnects."""
    from directive_queue_mcp import runner as queue_runner
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    monkeypatch.setattr(doctor, "_queue_head_timestamp", lambda root: 2000)
    monkeypatch.setattr(queue_runner, "_proc_started", lambda pid: 1000.0)
    st = s(tmp_path)
    procs = [server_proc(r"C:\Github\AgentFlow")]
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            process_lister=lambda: procs, which=lambda c: "x",
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    hit = [msg for ok, msg in results if not ok and msg.startswith("queue mcp:")]
    assert len(hit) == 1 and "reconnect the queue MCP" in hit[0]
    found = doctor.findings(st, mcp_registration=lambda: registration(st),
                            process_lister=lambda: procs, which=lambda c: "x",
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    warns = [f for f in found if f.check_id == "queue_mcp.stale_server"]
    assert len(warns) == 1
    assert warns[0].severity == "warn"
    assert warns[0].fix_hint == "reconnect the queue MCP (/mcp in Claude Code)"


# --- queue-MCP launcher rows (MCP_Stay_Current_Directive 4.5) -------------------

A40 = "a" * 40
B40 = "b" * 40


def _launcher_git(repo, *args):
    if args[0] == "rev-parse":
        return 0, B40 + "\n"
    if args[0] == "diff":
        return 1, ""
    return 1, ""


def test_launcher_checks_fail_when_pinned(tmp_path):
    st = s(tmp_path)
    state = {"pinned": True, "good_sha": A40, "pinned_sha": B40, "fast_exits": 3}
    rows = doctor.launcher_checks(st, state_reader=lambda path: state,
                                  git=_launcher_git, repo_dir=tmp_path)
    assert rows == [(False, "queue MCP launcher is pinned to aaaaaaa: the new code at "
                            "bbbbbbb crashed 3 times on start; fix the code, then "
                            "reconnect directive-queue by name")]
    assert doctor._classify(rows[0][1], 1)[:2] == ("queue_mcp.launcher_pinned", "fail")


def test_launcher_checks_pinned_row_names_the_pinned_sha_not_the_disk(tmp_path):
    st = s(tmp_path)
    state = {"pinned": True, "good_sha": A40, "pinned_sha": "c" * 40, "fast_exits": 3}
    rows = doctor.launcher_checks(st, state_reader=lambda path: state,
                                  git=_launcher_git, repo_dir=tmp_path)
    assert "the new code at ccccccc crashed 3 times" in rows[0][1]   # disk is bbbbbbb


def test_launcher_checks_warn_on_plain_registration(tmp_path):
    st = s(tmp_path)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text("[mcp]\nself_refresh = true\n", encoding="utf-8")
    st.source = str(cfg)
    rows = doctor.launcher_checks(st, registration=registration(st),
                                  state_reader=lambda path: {},
                                  git=_launcher_git, repo_dir=tmp_path)
    assert rows == [(False, "self_refresh is on but directive-queue is registered as "
                            "the plain server; re-run setup to register the launcher")]
    assert doctor._classify(rows[0][1], 1)[:2] == ("queue_mcp.plain_registration", "warn")


def test_launcher_checks_warn_on_stale_launcher(tmp_path):
    st = s(tmp_path)
    state = {"launcher_sha": A40}
    rows = doctor.launcher_checks(st, state_reader=lambda path: state,
                                  git=_launcher_git, repo_dir=tmp_path)
    assert rows == [(False, "the launcher is stale; /mcp reconnect directive-queue "
                            "(name it, a bare reconnect skips connected servers)")]
    assert doctor._classify(rows[0][1], 1)[:2] == ("queue_mcp.stale_launcher", "warn")


# --- the degraded-install capability report ------------------------------------
#
# A Newcomer install with no CLIs still works: absent optional things report
# "absent (optional)" and stay green; a check that is required still fails.


def test_a_missing_cli_is_absent_optional_not_a_failure(tmp_path, monkeypatch):
    dead = [AccountCheck(False, "claude", "no output"), AccountCheck(False, "devin", "no output")]
    monkeypatch.setattr(doctor.accounts, "check_all", lambda st: dead)
    st = s(tmp_path)
    results = doctor.checks(st, mcp_registration=lambda: None, which=lambda c: None,
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    assert all(ok for ok, _ in results)
    msgs = [m for _, m in results]
    assert any("account claude: cli absent (optional)" in m for m in msgs)
    assert any("mcp directive-queue: claude CLI absent (optional)" in m for m in msgs)


def test_a_present_cli_with_a_bad_account_still_fails(tmp_path, monkeypatch):
    bad = [AccountCheck(False, "claude", "account mismatch"), AccountCheck(True, "devin", "team-1")]
    monkeypatch.setattr(doctor.accounts, "check_all", lambda st: bad)
    st = s(tmp_path)
    results = doctor.checks(st, mcp_registration=lambda: registration(st), which=lambda c: "x",
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    assert not all(ok for ok, _ in results)


def cap_settings(tmp_path, **kw):
    st = s(tmp_path)
    st.claude_cli, st.devin_cli = "claude", "devin"
    st.agents, st.chat, st.secrets_file = {}, {}, None
    for k, v in kw.items():
        setattr(st, k, v)
    return st


def test_capability_report_renders_present_and_absent(tmp_path):
    caps = doctor.capabilities(cap_settings(tmp_path), which=lambda c: None, env={})
    have = {n: (p, r) for _, n, p, r in caps}
    for cli in ("claude", "devin", "openclaw", "gh"):
        assert have[cli][0] is False
    assert have["deterministic"][0] is True
    assert have["free"][0] is False and "no free-tier key" in have["free"][1]
    assert have["cheap"][0] is False and have["strong"][0] is False
    assert have["web"][0] is True
    assert have["telegram"][0] is False and "not configured" in have["telegram"][1]
    text = doctor.capabilities_text(caps)
    assert "agents:" in text and "lanes:" in text and "adapters:" in text
    assert "absent (optional" in text
    assert "verdict:" in text and "dispatches unavailable" in text


def test_the_free_lane_lights_up_from_env_or_the_secrets_file(tmp_path):
    st = cap_settings(tmp_path)
    caps = doctor.capabilities(st, which=lambda c: None, env={"GROQ_API_KEY": "x"})
    assert {n: p for _, n, p, _ in caps}["free"] is True
    sf = tmp_path / "secrets.env"
    sf.write_text("OTHER=x\nOPENROUTER_API_KEY=sk-or-1\n", encoding="utf-8")
    st.secrets_file = sf
    caps = doctor.capabilities(st, which=lambda c: None, env={})
    assert {n: p for _, n, p, _ in caps}["free"] is True


def test_the_vercel_gateway_key_is_seen_in_the_secrets_file(tmp_path):
    assert "AI_GATEWAY_API_KEY" in doctor.KEY_VARS
    st = cap_settings(tmp_path)
    sf = tmp_path / "secrets.env"
    sf.write_text("OTHER=x\nAI_GATEWAY_API_KEY=v0-fake\n", encoding="utf-8")
    st.secrets_file = sf
    caps = doctor.capabilities(st, which=lambda c: None, env={})
    assert {n: p for _, n, p, _ in caps}["free"] is True


def test_env_shadowing_secrets_file_warns(tmp_path, monkeypatch):
    """Secrets_Set: env value differing from the file warns by hash, never
    printing either value; same/env-only/file-only/no-file stay quiet."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = cap_settings(tmp_path)
    sf = tmp_path / "secrets.env"
    sf.write_text("GEMINI_API_KEY=file-value\n", encoding="utf-8")
    st.secrets_file = sf
    msgs = [m for _, m in doctor.checks(st, which=lambda c: None, env={"GEMINI_API_KEY": "env-value"})]
    assert any(m == "GEMINI_API_KEY: env var overrides a different value in "
                    "secrets_file (clients read env first); remove the env var "
                    "or run agentflow secrets set" for m in msgs)
    assert not any("file-value" in m or "env-value" in m for m in msgs)
    # same value, env only, file only, no file: no warning
    same = [m for _, m in doctor.checks(st, which=lambda c: None, env={"GEMINI_API_KEY": "file-value"})]
    assert not any("env var overrides" in m for m in same)
    fonly = [m for _, m in doctor.checks(st, which=lambda c: None, env={})]
    assert not any("env var overrides" in m for m in fonly)
    st.secrets_file = tmp_path / "absent.env"
    envonly = [m for _, m in doctor.checks(st, which=lambda c: None, env={"GEMINI_API_KEY": "x"})]
    assert not any("env var overrides" in m for m in envonly)


def test_a_configured_lane_still_needs_the_claude_cli(tmp_path):
    st = cap_settings(tmp_path, agents={"cheap": "openrouter/m", "strong": "sonnet"})
    have = {n: p for _, n, p, _ in
            doctor.capabilities(st, which=lambda c: "x", env={})}
    assert have["cheap"] and have["strong"]
    have = {n: p for _, n, p, _ in
            doctor.capabilities(st, which=lambda c: None, env={})}
    assert not have["cheap"] and not have["strong"]


def test_adapters_report_tokens(tmp_path):
    st = cap_settings(tmp_path, chat={"adapters": ["telegram"],
                                      "telegram": {"token_env": "AF_TEST_TG"}})
    have = {n: (p, r) for _, n, p, r in doctor.capabilities(st, which=lambda c: None, env={})}
    assert have["telegram"] == (False, "no token")
    assert have["slack"] == (False, "not configured")
    have = {n: p for _, n, p, _ in
            doctor.capabilities(st, which=lambda c: None, env={"AF_TEST_TG": "t"})}
    assert have["telegram"] is True


def test_the_verdict_names_ready_and_not_yet(tmp_path):
    st = cap_settings(tmp_path)
    caps = doctor.capabilities(st, which=lambda c: "x" if c == "claude" else None,
                               env={"OPENROUTER_API_KEY": "k"})
    text = doctor.capabilities_text(caps)
    assert "ready: queue, board, web UI, pulse, free-model specialists" in text
    assert "not yet: Devin dispatch" in text


def test_normal_doctor_prints_the_capability_section(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    monkeypatch.setattr(doctor, "read_mcp_registration", lambda st: registration(st))
    # The canonical-remote section audits the REAL checkout (REPO_ROOT): with a
    # few hundred upstream directive/* refs its merge-base storm outlives the
    # test timeout. It has its own suite below; here it is display chrome.
    monkeypatch.setattr(doctor, "canonical_lines", lambda *a, **k: [])
    fake_home = tmp_path / "home"                      # no statusLine: "not configured"
    (fake_home / ".claude").mkdir(parents=True)
    (fake_home / ".claude" / "settings.json").write_text(
        json.dumps({"cleanupPeriodDays": 3650}), encoding="utf-8")
    monkeypatch.setattr(doctor.Path, "home", lambda: fake_home)
    st = cap_settings(tmp_path)
    assert doctor.main(st) == 0
    out = capsys.readouterr().out
    assert "capabilities:" in out and "verdict:" in out


def test_capabilities_only_skips_the_pass_fail_checks(tmp_path, capsys):
    assert doctor.main(cap_settings(tmp_path), capabilities_only=True) == 0
    out = capsys.readouterr().out
    assert "capabilities:" in out and "verdict:" in out and "PASS" not in out


# ---- findings as data (Doctor_Findings_Data_Directive) ------------------------------------

def test_findings_exit_0_when_every_finding_is_ok(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    found = doctor.findings(st, mcp_registration=lambda: registration(st), fastpath_checks=lambda s: [],
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    assert all(f.severity == "ok" and f.fix_hint == "" for f in found)
    assert doctor.exit_code(found) == 0
    ids = [f.check_id for f in found]
    assert "account.claude" in ids and "protected_repo.here" in ids and "state_dir.writable" in ids
    assert len(ids) == len(set(ids))                                   # every id unique


def test_findings_exit_1_when_only_multiple_queue_servers(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    procs = [queue_proc(r"C:\Github\AgentFlow"), queue_proc(r"C:\Github\DirectiveQueueMCP")]
    found = doctor.findings(st, mcp_registration=lambda: registration(st), process_lister=lambda: procs,
                            which=lambda c: "x", fastpath_checks=lambda s: [],
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    bad = [f for f in found if f.severity != "ok"]
    assert [(f.check_id, f.severity) for f in bad] == [("queue_servers.single_instance", "warn")]
    assert "directive_queue_mcp.server" in bad[0].fix_hint
    assert doctor.exit_code(found) == 1


def test_findings_exit_2_on_any_fail(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all",
                        lambda st: [AccountCheck(False, "claude", "not logged in")])
    st = s(tmp_path)
    found = doctor.findings(st, mcp_registration=lambda: registration(st), which=lambda c: "x",
                            fastpath_checks=lambda s: [],
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    acct = next(f for f in found if f.check_id == "account.claude")
    assert acct.severity == "fail" and acct.fix_hint.startswith("run `claude auth login`")
    assert doctor.exit_code(found) == 2


def test_checks_is_unchanged_by_the_wrapper(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    kw = dict(mcp_registration=lambda: None, which=lambda c: "x", fastpath_checks=lambda s: [],
              statusline_settings_path=healthy_statusline(tmp_path, st))
    # checks() and findings() run back to back, so anything wall-clock-derived in a row
    # can legitimately tick between them (the plan-usage snapshot age crossing a minute,
    # the 30s-cached free RAM expiring). Pin both so the test compares the wrapper, not
    # the clock (flaked on the verify gates of PRs #847 and #848).
    real_statusline_checks, fixed_now = doctor.statusline_checks, datetime.now().astimezone()
    monkeypatch.setattr(doctor, "statusline_checks",
                        lambda settings, settings_path=None, now=None:
                        real_statusline_checks(settings, settings_path, now=fixed_now))
    monkeypatch.setattr(doctor, "_free_ram_gb", lambda: 16.0)
    # Live dispatch records can appear, finish or change liveness between the
    # two scans when the suite runs on a machine whose tower is up; the wrapper
    # contract is not the live-run feed.
    monkeypatch.setattr(doctor, "dispatch_permission_checks", lambda settings: [])
    pairs = doctor.checks(st, **kw)
    found = doctor.findings(st, **kw)
    assert [(f.severity == "ok", f.message) for f in found] == pairs


def test_fastpath_findings_get_ids_in_order(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    fp = lambda s: [(True, "fastpath: tailnet ip 100.1.2.3"), (False, "fastpath: peer x not probed")]
    peers = lambda s: [(False, "fastpath: peer x fastpath_timeout - "
                            "tailnet or the peer's collective-serve is down")]
    found = doctor.findings(st, mcp_registration=lambda: registration(st), fastpath_checks=fp,
                            peer_checks=peers,
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    fps = [(f.check_id, f.severity) for f in found if f.check_id.startswith("fastpath")]
    # the probe's own "not probed" row is filtered; the structured peer row is a warn
    assert fps == [("fastpath.1", "ok"), ("fastpath.2", "warn")]


def test_json_output_has_the_expected_keys(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    monkeypatch.setattr(doctor, "read_mcp_registration", lambda settings: registration(st))
    monkeypatch.setattr("agentflow_loop.collective_serve.fastpath_checks", lambda settings: [])
    fake_home = tmp_path / "home"                      # no .claude: "statusline: not configured"
    fake_home.mkdir()
    monkeypatch.setattr(doctor.Path, "home", lambda: fake_home)
    code = doctor.main(st, json_output=True)
    items = json.loads(capsys.readouterr().out)
    assert isinstance(items, list) and items
    # `data` joined the shape with Defender_Exclusions_Doctor (defender state).
    assert all(set(i) == {"check_id", "severity", "message", "fix_hint",
                          "repairable", "data"} for i in items)
    assert code in (0, 1, 2)


def test_apply_fixes_touches_only_repairable_findings():
    ran = []
    fixable = doctor.Finding("demo.fixable", "fail", "broken", "do x", repairable=True)
    manual = doctor.Finding("demo.manual", "fail", "broken too", "clone it", repairable=False)
    repairs = {"demo.fixable": lambda: ran.append("fixable"), "demo.manual": lambda: ran.append("manual")}
    applied = doctor.apply_fixes([fixable, manual], repairs=repairs)
    assert applied == [fixable] and ran == ["fixable"]


def test_no_existing_check_is_repairable(tmp_path, monkeypatch):
    """--fix must never cross the trust boundary; today nothing qualifies at all."""
    monkeypatch.setattr(doctor.accounts, "check_all", lambda st: [AccountCheck(False, "claude", "no")])
    st = s(tmp_path, protected=())
    st.protected = frozenset({"Gone"})
    found = doctor.findings(st, mcp_registration=lambda: None, which=lambda c: "x",
                            fastpath_checks=lambda s: [(False, "fastpath: token file missing")],
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    assert found and not any(f.repairable for f in found)
    assert doctor.REPAIRS == {} and doctor.apply_fixes(found) == []


# ---- live scheduled-task state ---------------------------------------------
#
# "Disabled" in a config or a memory note is a claim, not a fact: doctor asks
# schtasks. Pulse and Web are always expected; Chat only when [chat] adapters
# is non-empty. An unreadable task list is informational, never a failure.


def _tasks_csv(*rows):
    header = '"HostName","TaskName","Next Run Time","Status"'
    return "\n".join([header] + [f'"H","\\{n}","t","{st}"' for n, st in rows])


def test_list_scheduled_tasks_parses_schtasks_csv_and_strips_the_backslash():
    tasks = doctor.list_scheduled_tasks(lambda: _tasks_csv(
        ("AgentFlow Pulse", "Ready"), ("AgentFlow Web", "Disabled"), ("Other", "Running")))
    assert tasks == {"AgentFlow Pulse": "Ready", "AgentFlow Web": "Disabled",
                     "Other": "Running"}


def test_list_scheduled_tasks_returns_empty_on_any_failure():
    assert doctor.list_scheduled_tasks(lambda: None) == {}
    assert doctor.list_scheduled_tasks(lambda: "") == {}

    def boom():
        raise OSError("no schtasks")
    assert doctor.list_scheduled_tasks(boom) == {}


def _verbose_tasks_csv(*rows):
    header = '"HostName","TaskName","Next Run Time","Status","Task To Run"'
    lines = []
    for name, status, action in rows:
        action = action.replace('"', '""')
        lines.append(f'"H","\\{name}","t","{status}","{action}"')
    return "\n".join([header] + lines)


def _target_csv_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    root = st.workspace / "Here"
    exe = root / "pythonw.exe"
    script = root / "run_hidden.pyw"
    exe.write_text("", encoding="utf-8")
    script.write_text("", encoding="utf-8")
    return st, exe, script


def test_scheduled_task_targets_are_ok_when_every_workspace_path_exists(tmp_path, monkeypatch):
    st, exe, script = _target_csv_settings(tmp_path, monkeypatch)
    action = f'"{exe}" "{script}"'
    csv_text = _verbose_tasks_csv(
        ("AgentFlow Pulse", "Ready", action),
        ("AgentFlow Web", "Ready", action),
        ("AgentFlow Collective", "Ready", action))
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            which=lambda c: "x", task_lister=lambda: csv_text,
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    assert (True, "scheduled task targets: all referenced files exist") in results


def test_task_target_paths_find_a_cmd_inside_nested_cmd_c_quoting(tmp_path):
    st = s(tmp_path)
    script = st.workspace / "Here" / "overseer_deck.cmd"
    script.write_text("", encoding="utf-8")
    action = f'cmd.exe /c "set OVERSEER_PROJECT_DIR={st.workspace}&& "{script}""'
    assert str(script) in doctor._task_target_paths(action, st.workspace)


def test_a_missing_scheduled_task_target_is_a_fail_naming_task_and_path(tmp_path, monkeypatch):
    st, exe, _script = _target_csv_settings(tmp_path, monkeypatch)
    missing = st.workspace / "Here" / "missing_run_hidden.pyw"
    action = f'"{exe}" "{missing}"'
    csv_text = _verbose_tasks_csv(
        ("AgentFlow Pulse", "Ready", action),
        ("AgentFlow Web", "Ready", f'"{exe}" "{_script}"'),
        ("AgentFlow Collective", "Ready", f'"{exe}" "{_script}"'))
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            which=lambda c: "x", task_lister=lambda: csv_text,
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    row = f'scheduled task targets: "AgentFlow Pulse" missing {missing}'
    assert (False, row) in results
    assert doctor.severity(False, row) == "fail"


def test_a_missing_disabled_task_target_is_a_warn(tmp_path, monkeypatch):
    st, exe, _script = _target_csv_settings(tmp_path, monkeypatch)
    missing = st.workspace / "Here" / "rollback_missing.pyw"
    csv_text = _verbose_tasks_csv(
        ("AgentFlow Pulse", "Ready", f'"{exe}" "{_script}"'),
        ("AgentFlow Web", "Ready", f'"{exe}" "{_script}"'),
        ("AgentFlow Collective", "Ready", f'"{exe}" "{_script}"'),
        ("Rollback Copy", "Disabled", f'"{exe}" "{missing}"'))
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            which=lambda c: "x", task_lister=lambda: csv_text,
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    row = f'scheduled task targets: "Rollback Copy" missing {missing} (disabled)'
    assert (False, row) in results
    assert doctor.severity(False, row) == "warn"


def test_an_unreadable_task_list_is_informational(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            task_lister=lambda: None,
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    assert (True, "scheduled tasks: schtasks unreadable - skipped") in results
    assert not any(m.startswith("scheduled task targets:") for _ok, m in results)


def test_expected_tasks_ready_and_running_are_green(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    st.chat = {"adapters": ["telegram"]}
    csv_text = _tasks_csv(("AgentFlow Pulse", "Ready"), ("AgentFlow Web", "Running"),
                          ("AgentFlow Chat", "Running"),
                          ("AgentFlow Boot Overseer", "Ready"),
                          ("AgentFlow Core", "Ready"))
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            which=lambda c: "x", task_lister=lambda: csv_text,
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    task_msgs = [m for ok, m in results if m.startswith("scheduled task")]
    assert len(task_msgs) == 5
    assert all(ok for ok, m in results if m.startswith("scheduled task"))
    assert any('"AgentFlow Chat": running' in m for m in task_msgs)


def test_a_disabled_expected_task_is_a_warn_with_the_enable_fix(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    csv_text = _tasks_csv(("AgentFlow Pulse", "Disabled"), ("AgentFlow Web", "Ready"),
                          ("AgentFlow Collective", "Ready"))
    found = doctor.findings(st, mcp_registration=lambda: registration(st),
                            which=lambda c: "x", task_lister=lambda: csv_text,
                            fastpath_checks=lambda s: [],
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    f = next(f for f in found if f.check_id == "task.pulse.disabled")
    assert f.severity == "warn"
    assert f.fix_hint == 'schtasks /Change /TN "AgentFlow Pulse" /ENABLE'
    assert doctor.exit_code(found) == 1


def test_a_missing_task_is_informational_and_names_install_task(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    csv_text = _tasks_csv(("AgentFlow Pulse", "Ready"), ("AgentFlow Collective", "Ready"))
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            which=lambda c: "x", task_lister=lambda: csv_text,
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    assert all(ok for ok, _ in results)
    assert any('scheduled task "AgentFlow Web": not registered - '
               'run `agentflow install-task web`' == m for _, m in results)


def test_the_chat_task_is_only_expected_when_adapters_are_configured(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)                                   # no .chat attribute at all
    csv_text = _tasks_csv(("AgentFlow Pulse", "Ready"), ("AgentFlow Web", "Ready"))
    kw = dict(mcp_registration=lambda: registration(st), which=lambda c: "x",
              task_lister=lambda: csv_text,
              statusline_settings_path=healthy_statusline(tmp_path, st))
    msgs = [m for _, m in doctor.checks(st, **kw)]
    assert not any("AgentFlow Chat" in m for m in msgs)
    st.chat = {"adapters": ["telegram"]}
    msgs = [m for _, m in doctor.checks(st, **kw)]
    assert any('"AgentFlow Chat": not registered - run `agentflow install-task chat`' in m
               for m in msgs)


def test_identity_is_informational_until_a_key_exists_then_names_its_fingerprint(tmp_path):
    from types import SimpleNamespace
    from directive_queue_mcp import identity
    st = SimpleNamespace(state_dir=tmp_path / "state", name="personal-laptop")
    ok, msg = doctor.identity_check(st)
    assert ok and "run `agentflow identity init`" in msg
    p = identity.init(st.state_dir, st.name)
    ok, msg = doctor.identity_check(st)
    raw, _ = identity.load_public(p.pub)
    assert ok and identity.fingerprint(raw) in msg
    p.pub.write_text("garbage", encoding="ascii")
    ok, msg = doctor.identity_check(st)
    assert not ok and msg.startswith("identity: unreadable")
    assert doctor._classify(msg, 1)[:2] == ("identity.key", "fail")


def test_the_mailbox_task_is_a_self_restarting_server():
    cmd = install_task.server_command("mailbox", shim=True)
    assert "AgentFlow Mailbox" in cmd and "agentflow_loop.cli mailbox serve'" in cmd
    assert "AtLogOn" in cmd and "IgnoreNew" in cmd and "Minutes 5" in cmd


def _with_mailbox(tmp_path, hubs):
    st = s(tmp_path)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text("[mailbox]\nhub_url = " + json.dumps(hubs) + "\n", encoding="utf-8")
    st.source = cfg
    return st


def test_mailbox_hubs_are_probed_and_a_down_hub_is_a_warn(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    monkeypatch.setattr(doctor, "read_mcp_registration", lambda settings: None)
    # the conftest forces the relay off so no test touches real git; this test wants the
    # block's default branch named, and open_relay stubbed so the check never fetches
    monkeypatch.delenv("AGENTFLOW_MAILBOX_RELAY")
    monkeypatch.setattr("agentflow_loop.mailbox_relay.open_relay",
                        lambda block, repo=None, env=None: None)
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789", "http://100.1.2.3:8789"])
    probe = lambda hub: (False, "unreachable (refused)") if "62" in hub else (True, "answers")
    found = {f.message: f for f in doctor.findings(
        st, hub_probe=probe, which=lambda _: None,
        statusline_settings_path=healthy_statusline(tmp_path, st))}
    down = found["mailbox hub http://100.64.10.1:8789: unreachable (refused)"]
    assert down.severity == "warn" and "install-task mailbox" in down.fix_hint
    assert found["mailbox hub http://100.1.2.3:8789: answers"].severity == "ok"
    relay = [m for m in found if m.startswith("mailbox relay:")]
    assert relay == ["mailbox relay: claude/mailbox-relay - off, no canonical remote "
                     "resolved for the relay"] and found[relay[0]].severity == "ok"


def test_doctor_manager_row_absent_without_health(tmp_path):
    """Mailbox_Manager: one `mailbox manager:` row per hub that answered with a
    payload - the ok verdict is info-quiet, degraded warns, wedged fails."""
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789",
                                  "http://100.1.2.3:8789"])
    probe = lambda hub: (True, "answers", {"ids_per_min": 0.0}) if "62" in hub \
        else (True, "answers")
    rows = doctor.mailbox_checks(st, probe)
    mgr = [m for _ok, m in rows if m.startswith("mailbox manager:")]
    assert mgr == ["mailbox manager: ok"]           # only the payload hub prints
    st.state_dir.mkdir(parents=True, exist_ok=True)
    (st.state_dir / "mailbox-bridge-health.json").write_text(
        json.dumps({"failing_rounds": 3}), encoding="utf-8")
    rows = doctor.mailbox_checks(st, probe)
    mgr = [m for _ok, m in rows if m.startswith("mailbox manager:")]
    assert len(mgr) == 1 and "wedged" in mgr[0] and "failing_rounds=3" in mgr[0]
    assert doctor.severity(False, mgr[0]) == "fail"
    assert doctor.severity(False, "mailbox manager: degraded (x)") == "warn"
    assert doctor.severity(True, "mailbox manager: ok") == "ok"


def test_no_mailbox_block_means_no_hub_lines(tmp_path):
    st = s(tmp_path)
    no_hub = lambda rows: [r for r in rows if not r[1].startswith("wake:")]
    assert no_hub(doctor.mailbox_checks(st, probe=lambda hub: 1 / 0)) == []
    st.source = tmp_path / "missing.toml"
    assert no_hub(doctor.mailbox_checks(st, probe=lambda hub: 1 / 0)) == []


def test_a_down_hub_never_blocks_installing_a_task(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(doctor, "checks", lambda settings: [
        (True, "state dir: ok"), (False, "mailbox hub http://100.64.10.1:8789: unreachable")])
    monkeypatch.setattr(install_task.subprocess, "run",
                        lambda *a, **k: ran.append(a) or SimpleNamespace(returncode=0, stdout="",
                                                                          stderr=""))
    # recycle=False: this test is about the doctor gate; the post-register
    # recycle has its own tests in test_mailbox_recycle.py.
    assert install_task.main(s(tmp_path), "mailbox", recycle=False) == 0 and ran


def test_a_warn_level_finding_never_blocks_installing_a_task(tmp_path, monkeypatch):
    # 2026-09-26: a "directive lint:" row doctor itself rates warn blocked install-task.
    ran = []
    rows = [(True, "state dir: ok"),
            (False, "directive lint: 2 error(s), 1 warning(s)"),
            (False, "queue servers: 2 running (a, b)")]
    assert {doctor.severity(ok, m) for ok, m in rows} == {"ok", "warn"}
    monkeypatch.setattr(doctor, "checks", lambda settings: rows)
    monkeypatch.setattr(install_task.subprocess, "run",
                        lambda *a, **k: ran.append(a) or SimpleNamespace(returncode=0, stdout="",
                                                                          stderr=""))
    assert install_task.main(s(tmp_path), "pulse") == 0 and ran


def test_a_fail_level_finding_still_blocks_installing_a_task(tmp_path, monkeypatch):
    ran = []
    rows = [(True, "state dir: ok"),
            (False, "directive lint: 2 error(s), 1 warning(s)"),
            (False, "queue gates: 1 prose hold (R/X.md)")]
    assert doctor.severity(*rows[-1]) == "fail"
    monkeypatch.setattr(doctor, "checks", lambda settings: rows)
    monkeypatch.setattr(install_task.subprocess, "run", lambda *a, **k: ran.append(a))
    assert install_task.main(s(tmp_path), "pulse") == 1 and ran == []


def test_a_disabled_web_task_is_the_postponed_state_not_a_warn(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    csv_text = _tasks_csv(("AgentFlow Pulse", "Ready"), ("AgentFlow Web", "Disabled"),
                          ("AgentFlow Collective", "Ready"))
    found = doctor.findings(st, mcp_registration=lambda: registration(st),
                            which=lambda c: "x", task_lister=lambda: csv_text,
                            fastpath_checks=lambda s: [],
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    web = next(f for f in found if "AgentFlow Web" in f.message)
    assert web.severity == "ok" and "postponed" in web.message
    assert doctor.exit_code(found) == 0


def test_no_memory_block_no_triage_means_no_memory_lines(tmp_path):
    st = s(tmp_path)
    assert doctor.memory_checks(st, probe=lambda base: 1 / 0) == []


def test_a_configured_memory_service_is_probed_and_down_is_a_fail(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    st.memory = {"port": 8007, "bind": "127.0.0.1"}
    st.memory_sse = "http://127.0.0.1:8007/sse"
    found = {f.message: f for f in doctor.findings(
        st, memory_probe=lambda base: (False, "unreachable (refused)"), which=lambda _: None)}
    down = found["memory service http://127.0.0.1:8007: unreachable (refused)"]
    assert down.severity == "fail" and "install-task memory" in down.fix_hint


def test_the_memory_probe_rides_memory_sse_for_remote_services(tmp_path):
    st = s(tmp_path)
    st.memory = {"sse": "http://100.1.2.3:8007/sse"}
    st.memory_sse = "http://100.1.2.3:8007/sse"
    seen = []
    doctor.memory_checks(st, probe=lambda base: seen.append(base) or (True, "answers"))
    assert seen == ["http://100.1.2.3:8007"]


def test_memory_mcp_row_probes_the_streamable_endpoint_through_the_same_seam(tmp_path):
    """MCP_Compat_1: a set memory_mcp adds one row that POSTs initialize at it,
    through the injected probe (no socket)."""
    st = s(tmp_path)
    st.memory = {"port": 8007, "bind": "127.0.0.1"}
    st.memory_sse = "http://127.0.0.1:8007/sse"
    st.memory_mcp = "http://127.0.0.1:8007/mcp"
    seen = []
    msgs = doctor.memory_checks(st, probe=lambda url: seen.append(url) or (True, "answers"))
    assert seen == ["http://127.0.0.1:8007", "http://127.0.0.1:8007/mcp"]
    assert (True, "memory mcp: http://127.0.0.1:8007/mcp answers") in msgs


def test_no_memory_mcp_means_no_extra_row(tmp_path):
    st = s(tmp_path)
    st.memory = {"port": 8007, "bind": "127.0.0.1"}
    st.memory_sse = "http://127.0.0.1:8007/sse"
    msgs = doctor.memory_checks(st, probe=lambda base: (True, "answers"))
    assert len(msgs) == 1 and not any(m.startswith("memory mcp") for _, m in msgs)


def test_a_silent_mcp_endpoint_is_a_warn_not_a_fail(tmp_path, monkeypatch):
    """/mcp down while /api/health answers (a pre-MCP_Compat_1 server): warn —
    the SSE clients still work; never a fail that would look like an outage."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    st.memory = {"port": 8007, "bind": "127.0.0.1"}
    st.memory_sse = "http://127.0.0.1:8007/sse"
    st.memory_mcp = "http://127.0.0.1:8007/mcp"
    answers = {"http://127.0.0.1:8007": (True, "answers"),
               "http://127.0.0.1:8007/mcp": (False, "unreachable (refused)")}
    found = {f.message: f for f in doctor.findings(
        st, memory_probe=lambda url: answers[url], which=lambda _: None)}
    row = found["memory mcp: http://127.0.0.1:8007/mcp unreachable (refused)"]
    assert row.severity == "warn" and row.check_id == "memory.mcp_endpoint"


def test_memory_triage_on_with_nothing_answering_is_a_warn(tmp_path):
    st = s(tmp_path)
    st.memory_triage = True
    msgs = doctor.memory_checks(st, probe=lambda base: 1 / 0)
    assert [ok for ok, _ in msgs] == [False]
    assert msgs[0][1].startswith("memory triage: on, but no memory service answers")
    assert "no [memory] block" in msgs[0][1]


def test_a_down_memory_service_never_blocks_installing_a_task(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(doctor, "checks", lambda settings: [
        (True, "state dir: ok"),
        (False, "memory service http://127.0.0.1:8007: unreachable (refused)"),
        (False, "memory triage: on, but no memory service answers")])
    monkeypatch.setattr(install_task.subprocess, "run",
                        lambda *a, **k: ran.append(a) or SimpleNamespace(returncode=0, stdout="",
                                                                          stderr=""))
    assert install_task.main(s(tmp_path), "memory") == 0 and ran


def test_fastpath_checks_never_block_installing_a_task(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(doctor, "checks", lambda settings: [
        (True, "state dir: ok"),
        (False, "fastpath: 'AgentFlow Collective' scheduled task not registered")])
    monkeypatch.setattr(install_task.subprocess, "run",
                        lambda *a, **k: ran.append(a) or SimpleNamespace(returncode=0, stdout="",
                                                                          stderr=""))
    assert install_task.main(s(tmp_path), "collective") == 0 and ran


def test_non_exempt_fail_still_blocks_installing_a_task(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(doctor, "checks", lambda settings: [
        (True, "state dir: ok"),
        (False, "state dir: not writable")])
    monkeypatch.setattr(install_task.subprocess, "run", lambda *a, **k: ran.append(a))
    assert doctor.severity(False, "state dir: not writable") == "fail"
    assert install_task.main(s(tmp_path), "pulse") == 1 and ran == []


def test_a_task_priority_fail_never_blocks_installing_a_task(tmp_path, monkeypatch):
    """The reported deadlock (2026-10-05): doctor's fix for a below-Normal
    priority IS `agentflow install-task`, so the row cannot count against the
    gate - `task priority` rows classify fail via the unrecognised fallback."""
    ran = []
    row = 'task priority "AgentFlow Pulse": 7 (below Normal) - ' \
          "re-register with `agentflow install-task`"
    assert doctor.severity(False, row) == "fail"
    monkeypatch.setattr(doctor, "checks", lambda settings: [
        (True, "state dir: ok"), (False, row)])
    monkeypatch.setattr(install_task.subprocess, "run",
                        lambda *a, **k: ran.append(a) or SimpleNamespace(returncode=0, stdout="",
                                                                          stderr=""))
    assert install_task.main(s(tmp_path), "pulse") == 0 and ran


def test_a_task_priority_fail_for_another_task_never_blocks_either(tmp_path, monkeypatch):
    """The exemption is blanket across task names, not scoped to `which`: when
    several tasks sit at a stale priority, every install-task run must proceed -
    else each one waits on the others and nothing can be re-registered."""
    ran = []
    monkeypatch.setattr(doctor, "checks", lambda settings: [
        (True, "state dir: ok"),
        (False, 'task priority "AgentFlow Chat": 7 (below Normal) - '
                "re-register with `agentflow install-task`"),
        (False, 'task priority "AgentFlow Web": 7 (below Normal) - '
                "re-register with `agentflow install-task`")])
    monkeypatch.setattr(install_task.subprocess, "run",
                        lambda *a, **k: ran.append(a) or SimpleNamespace(returncode=0, stdout="",
                                                                          stderr=""))
    assert install_task.main(s(tmp_path), "pulse") == 0 and ran


def test_scheduled_task_rows_beside_a_priority_fail_never_block(tmp_path, monkeypatch):
    """The live failure mix: a disabled task row plus priority fails - all of
    them states re-registering rewrites, so install-task proceeds."""
    ran = []
    monkeypatch.setattr(doctor, "checks", lambda settings: [
        (True, "state dir: ok"),
        (False, 'scheduled task "AgentFlow Chat": disabled'),
        (False, 'task priority "AgentFlow Pulse": 7 (below Normal) - '
                "re-register with `agentflow install-task`")])
    monkeypatch.setattr(install_task.subprocess, "run",
                        lambda *a, **k: ran.append(a) or SimpleNamespace(returncode=0, stdout="",
                                                                          stderr=""))
    assert install_task.main(s(tmp_path), "pulse") == 0 and ran


def test_a_scheduled_task_target_fail_never_blocks_installing_a_task(tmp_path, monkeypatch):
    """A missing target is fixed by re-registration, so the new row is exempt from
    install-task's doctor gate just like the disabled/priority rows."""
    ran = []
    row = 'scheduled task targets: "AgentFlow Pulse" missing C:\\gone\\run_hidden.pyw'
    assert doctor.severity(False, row) == "fail"
    monkeypatch.setattr(doctor, "checks", lambda settings: [
        (True, "state dir: ok"), (False, row)])
    monkeypatch.setattr(install_task.subprocess, "run",
                        lambda *a, **k: ran.append(a) or SimpleNamespace(returncode=0, stdout="",
                                                                          stderr=""))
    assert install_task.main(s(tmp_path), "pulse") == 0 and ran


def test_an_unrelated_fail_beside_task_rows_still_blocks(tmp_path, monkeypatch):
    """The exemption must not open the gate wholesale: a real fail sitting next
    to the exempt scheduled-task rows still refuses the install."""
    ran = []
    monkeypatch.setattr(doctor, "checks", lambda settings: [
        (True, "state dir: ok"),
        (False, 'task priority "AgentFlow Pulse": 7 (below Normal) - '
                "re-register with `agentflow install-task`"),
        (False, "queue gates: 1 prose hold (R/X.md)")])
    monkeypatch.setattr(install_task.subprocess, "run", lambda *a, **k: ran.append(a))
    assert doctor.severity(False, "queue gates: 1 prose hold (R/X.md)") == "fail"
    assert install_task.main(s(tmp_path), "pulse") == 1 and ran == []


# ---- the status line that feeds official plan numbers --------------------------------
#
# Claude Code runs statusLine.command through bash: Windows backslashes are stripped
# and the script never runs (2026-09-25: no official plan numbers for days, the budget
# silently ran on estimates). Doctor reports; the fix is a settings.json edit.


def test_a_statusline_command_with_backslashes_fails_with_a_forward_slash_fix(tmp_path):
    st = s(tmp_path)
    path = _settings_file(tmp_path, r"python C:\GitHub\AgentFlow\scripts\statusline.py")
    ok, msg = doctor.statusline_checks(st, settings_path=path)[0]
    assert not ok
    assert "use forward slashes: python C:/GitHub/AgentFlow/scripts/statusline.py" in msg


def test_a_forward_slash_statusline_command_passes(tmp_path):
    st = s(tmp_path)
    path = _settings_file(tmp_path, "python C:/GitHub/AgentFlow/scripts/statusline.py")
    ok, msg = doctor.statusline_checks(st, settings_path=path)[0]
    assert ok and msg == "statusline: python C:/GitHub/AgentFlow/scripts/statusline.py"


def test_no_statusline_and_a_missing_settings_file_both_report_not_configured(tmp_path):
    st = s(tmp_path)
    expected = (True, "statusline: not configured (official plan numbers unavailable; "
                      "budget uses estimates)")
    assert doctor.statusline_checks(st, settings_path=tmp_path / "absent.json") == [expected]
    path = _settings_file(tmp_path)                          # {} - no statusLine key
    assert doctor.statusline_checks(st, settings_path=path) == [expected]


def test_no_plan_usage_file_ever_fails(tmp_path):
    st = s(tmp_path)
    path = _settings_file(tmp_path, "python C:/x/statusline.py")
    out = doctor.statusline_checks(st, settings_path=path)
    assert (False, "plan usage: no official snapshot ever recorded") in out


def test_a_two_minute_old_snapshot_reports_both_window_pcts(tmp_path):
    st = s(tmp_path)
    fresh_plan_usage(st, age_minutes=2)
    path = _settings_file(tmp_path, "python C:/x/statusline.py")
    ok, msg = doctor.statusline_checks(st, settings_path=path)[-1]
    assert ok and "2 min ago" in msg and "5h 5%" in msg and "7d 54%" in msg


def test_a_snapshot_older_than_a_day_is_informational_not_stale(tmp_path):
    st = s(tmp_path)
    fresh_plan_usage(st, age_minutes=26 * 60)
    path = _settings_file(tmp_path, "python C:/x/statusline.py")
    ok, msg = doctor.statusline_checks(st, settings_path=path)[-1]
    assert ok and "26h ago" in msg and "fine if no interactive Claude session ran" in msg


def test_unreadable_settings_json_is_informational_never_a_raise(tmp_path):
    st = s(tmp_path)
    path = _settings_file(tmp_path, raw="{ not json")
    ok, msg = doctor.statusline_checks(st, settings_path=path)[0]
    assert ok and msg.startswith("statusline: settings unreadable")


def test_checks_surfaces_the_backslash_statusline_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    fresh_plan_usage(st)
    path = _settings_file(tmp_path, r"python C:\GitHub\AgentFlow\scripts\statusline.py")
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            statusline_settings_path=path)
    failed = [m for ok, m in results if not ok]
    assert failed == [
        "statusline: command has backslashes - Claude Code runs it through "
        "bash, which strips them; use forward slashes: "
        "python C:/GitHub/AgentFlow/scripts/statusline.py",
        "statusline: legacy scripts/statusline.py writes to personal-laptop's "
        "state dir; use: python -m agentflow_loop.cli statusline",
    ]


def test_legacy_statusline_script_fails_on_a_non_laptop_install(tmp_path):
    st = s(tmp_path, name="tower-b")
    path = _settings_file(tmp_path, "python C:/GitHub/AgentFlow/scripts/statusline.py")
    out = doctor.statusline_checks(st, settings_path=path)
    assert any(
        "legacy scripts/statusline.py" in m
        and "python -m agentflow_loop.cli statusline" in m
        for _, m in out)
    # Only the legacy fail (not the backslash fail) is expected here
    assert not any("backslashes" in m for _, m in out)


def test_legacy_statusline_script_is_allowed_on_the_personal_laptop_install(tmp_path):
    st = s(tmp_path, name="personal-laptop")
    path = _settings_file(tmp_path, "python C:/GitHub/AgentFlow/scripts/statusline.py")
    out = doctor.statusline_checks(st, settings_path=path)
    assert not any("legacy scripts/statusline.py" in m for _, m in out)


def test_budget_checks_absent_without_budget_or_state_file(tmp_path):
    st = s(tmp_path)
    assert doctor.budget_checks(st) == []


def test_budget_checks_warns_when_calibration_tightens_below_configured(tmp_path):
    from agentflow_loop import state as loopstate
    st = s(tmp_path)
    st.budget = {"max_runs_per_day": 400}
    st.state_file = st.state_dir / "state.json"
    # `at` must stay inside OBSERVED_CAPACITY_TTL of the real clock: cfg() re-reads
    # the observation with its own now, so a hard-coded past date quietly expires.
    at = datetime.now().astimezone() - timedelta(minutes=34)
    loopstate.save(loopstate.State(observed_capacity={
        "at": at.isoformat(), "minutes": 268.3, "runs": 22,
        "source": "error"}), st.state_file)
    out = doctor.budget_checks(st, now=at + timedelta(minutes=34))
    assert len(out) == 1
    ok, msg = out[0]
    assert ok is False
    assert "400 -> 22" in msg and at.strftime("%Y-%m-%d %H:%M") in msg and "ttl 7d" in msg


def test_budget_checks_silent_when_source_is_not_genuine(tmp_path):
    from agentflow_loop import state as loopstate
    st = s(tmp_path)
    st.budget = {"max_runs_per_day": 400}
    st.state_file = st.state_dir / "state.json"
    loopstate.save(loopstate.State(observed_capacity={
        "at": "2026-09-25T10:26:00-04:00", "minutes": 268.3, "runs": 22, "source": ""}),
        st.state_file)
    assert doctor.budget_checks(st, now=datetime(2026, 9, 25, 11, 0).astimezone()) == []


def test_uncommitted_queue_checks_is_clean_by_default(tmp_path):
    st = s(tmp_path, protected=())
    assert doctor.uncommitted_queue_checks(st) == [
        (True, "queue commits: no uncommitted docs/directives/ changes")]


def test_uncommitted_queue_checks_flags_a_dirty_repo(tmp_path):
    st = s(tmp_path, protected=())
    repo = st.workspace / "SomeRepo"
    (repo / "docs" / "directives").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    f = repo / "docs" / "directives" / "D.md"
    f.write_text("# D\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.com",
                    "-c", "user.name=t", "commit", "-q", "-m", "init"], check=True)
    f.write_text("# D\n\nedited\n", encoding="utf-8")
    out = doctor.uncommitted_queue_checks(st)
    assert any(not ok and "SomeRepo" in msg and "uncommitted" in msg for ok, msg in out)


def test_opt_in_text_names_the_specialist_backend(tmp_path):
    st = cap_settings(tmp_path)
    assert "specialist backend: none" in doctor.opt_in_text(st)
    st.free = {"providers": ["openrouter"]}
    assert "specialist backend: native [free] lane" in doctor.opt_in_text(st)
    st.specialist = "some.mod:Spec"
    assert "specialist backend: some.mod:Spec" in doctor.opt_in_text(st)


def test_doctor_reports_a_clean_directive_lint_line(tmp_path, monkeypatch):
    """A workspace with no directive findings gets the clean one-liner."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    assert (True, "directive lint: clean") in results


def test_doctor_reports_directive_lint_errors(tmp_path, monkeypatch):
    """A malformed directive surfaces on the doctor line as counts + worst file,
    classified as a warn — doctor reports, it never gates the install."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    repo = st.workspace / "SomeRepo"
    (repo / "docs" / "directives").mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / "docs" / "directives" / "Bad_Directive.md").write_text(
        "# Bad\n\nNo verification section, and a Status the parser cannot place.\n\n"
        "<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
        "| Status | Draft (someone reviews first) |\n<!-- queue:end -->\n", encoding="utf-8")
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    hits = [(ok, m) for ok, m in results if m.startswith("directive lint:")]
    assert hits and hits[0][0] is False
    assert "error(s)" in hits[0][1] and "Bad_Directive.md" in hits[0][1]
    found = doctor.findings(st, mcp_registration=lambda: registration(st),
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    lint_finding = [f for f in found if f.check_id == "directive_lint.findings"]
    assert lint_finding and lint_finding[0].severity == "warn"


# --- the canonical-remote audit (Canonical_Remote_Directive item e) -----------------


def _git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t",
                        "-c", "user.email=t@e", *map(str, args)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout


def _two_remote_repo(bares_root, ws, name):
    """The Tower's remote shape, locally: `origin` is the mirror account
    (mirror-org), `upstream` carries the canonical account's URL."""
    ws.mkdir(parents=True, exist_ok=True)
    repo = ws / name
    _git(ws, "init", "-q", "-b", "main", str(repo))
    (repo / "f.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    for remote, acct in (("origin", "mirror-org"), ("upstream", "rfd62794")):
        bare = bares_root / acct / f"{name}.git"
        bare.parent.mkdir(parents=True, exist_ok=True)
        _git(bares_root, "init", "-q", "--bare", "-b", "main", str(bare))
        _git(repo, "remote", "add", remote, str(bare))
        _git(repo, "push", "-q", remote, "main")
    return repo


def test_url_account_reads_https_scp_and_local_paths():
    f = doctor._url_account
    assert f("https://github.com/rfd62794/AgentFlow.git") == "mirror-org"
    assert f("https://rfd62794@github.com/rfd62794/AgentFlow.git") == "rfd62794"
    assert f("git@github.com-personal:rfd62794/AgentFlow.git") == "rfd62794"
    assert f("git@github.com:rfd62794/AgentFlow.git") == "rfd62794"
    assert f("C:/Github/rfd62794/AgentFlow.git") == "rfd62794"
    assert f("") == ""


def test_canonical_section_names_the_mirror_and_the_canonical_remote(tmp_path):
    """Check 1, the Tower's shape: origin is the fork, canonical is
    reachable under another local name. Informational - and only then."""
    repo = _two_remote_repo(tmp_path / "bares", tmp_path / "ws", "Repo")
    text = "\n".join(doctor.canonical_lines(repo))
    assert "canonical remote:" in text
    assert "origin is mirror-org" in text
    assert "canonical (rfd62794) is reachable via upstream" in text


def test_canonical_section_is_silent_on_the_laptops_shape(tmp_path):
    """origin IS canonical and nothing diverges -> the section prints nothing."""
    ws = tmp_path / "ws"
    ws.mkdir()
    repo = ws / "Repo"
    _git(ws, "init", "-q", "-b", "main", str(repo))
    (repo / "f.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    bare = tmp_path / "bares" / "rfd62794" / "Repo.git"
    bare.parent.mkdir(parents=True)
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "-u", "origin", "main")
    assert doctor.canonical_lines(repo) == []


def test_canonical_findings_is_silent_when_no_canonical_remote_exists(tmp_path):
    """Item (f): a team-shaped checkout - no rfd62794 remote anywhere - has
    nothing to check. No findings, no noise, not an error."""
    ws = tmp_path / "ws"
    ws.mkdir()
    repo = ws / "ClientRepo"
    _git(ws, "init", "-q", "-b", "main", str(repo))
    _git(repo, "remote", "add", "origin", "https://github.com/SomeTeam/x.git")
    assert doctor.canonical_findings(repo, "ClientRepo") == []
    assert doctor.canonical_lines(repo) == []


def test_canonical_findings_names_a_multi_remote_checkout_with_no_canonical(tmp_path):
    """Verify_Head_Matches: several remotes, none canonical - verify's
    canonical-first resolution silently falls back to origin, so doctor says
    so. One remote only (item f's shape) still says nothing."""
    ws = tmp_path / "ws"
    ws.mkdir()
    repo = ws / "ClientRepo"
    _git(ws, "init", "-q", "-b", "main", str(repo))
    _git(repo, "remote", "add", "origin", "https://github.com/SomeTeam/x.git")
    _git(repo, "remote", "add", "upstream", "https://github.com/AnotherOrg/x.git")
    assert doctor.canonical_findings(repo, "ClientRepo") == [
        "verify: ClientRepo has remotes origin, upstream and no canonical name - "
        "verify resolves canonical-first; set [repos] canonical"]
    assert doctor.canonical_findings(repo, "ClientRepo", shape=False) == []
    text = "\n".join(doctor.canonical_lines(repo))
    assert "canonical remote:" in text and "no canonical name" in text


def test_canonical_findings_flag_a_mirror_only_directive_branch(tmp_path):
    """Check 2 - the 2026-09-25 Arch_Ratchet shape: a branch a mirror carries
    that canonical has no ref for at all."""
    repo = _two_remote_repo(tmp_path / "bares", tmp_path / "ws", "Repo")
    _git(repo, "branch", "directive/demo")
    _git(repo, "push", "-q", "origin", "directive/demo")          # mirror only
    findings = doctor.canonical_findings(repo, "Repo")
    assert any("directive/demo" in f and "on origin" in f
               and "upstream has no ref" in f for f in findings), findings


def test_canonical_findings_flag_a_real_divergence_not_lag(tmp_path):
    """Check 3: same branch on both copies, tips unrelated - a fork. A plain
    behind/ahead gap (one tip the other's ancestor) is lag, and is not flagged."""
    repo = _two_remote_repo(tmp_path / "bares", tmp_path / "ws", "Repo")
    _git(repo, "checkout", "-q", "-b", "directive/demo")
    (repo / "d.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "shared base")
    _git(repo, "push", "-q", "origin", "directive/demo")
    _git(repo, "push", "-q", "upstream", "directive/demo")
    # lag first: canonical moves ahead, the mirror's tip is its ancestor -
    # a straight ff gap, which is the mirror's job, not a finding.
    (repo / "d2.txt").write_text("b\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "canon ahead")
    _git(repo, "push", "-q", "upstream", "directive/demo")
    assert not any("diverged" in f
                   for f in doctor.canonical_findings(repo, "Repo"))
    # now a real fork: the mirror's copy of the branch points at a commit
    # sharing only the base. Planted as a tracking ref - the exact state a
    # fetch leaves, which is all this check reads.
    _git(repo, "checkout", "-q", "main")
    _git(repo, "checkout", "-q", "-b", "directive/forked")
    (repo / "d3.txt").write_text("c\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "the mirror's own commit")
    forked = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-q", "main")
    _git(repo, "update-ref", "refs/remotes/origin/directive/demo", forked)
    findings = doctor.canonical_findings(repo, "Repo")
    assert any("directive/demo" in f and "diverged" in f
               and "upstream" in f and "origin" in f for f in findings), findings


def test_reconcile_report_consolidates_findings_sorted_by_repo(tmp_path):
    """e.4: one pass over the whole workspace, findings 2 and 3 per repo, sorted.
    The informational check-1 line is doctor's, not the report's."""
    st = s(tmp_path, protected=())
    repo = _two_remote_repo(tmp_path / "bares", st.workspace, "Alpha")
    _git(repo, "branch", "directive/x")
    _git(repo, "push", "-q", "origin", "directive/x")             # mirror-only
    _two_remote_repo(tmp_path / "bares", st.workspace, "Beta")    # clean
    lines = doctor.reconcile_report(st)
    text = "\n".join(lines)
    assert "reconcile report" in text
    assert "Alpha: directive/x: on origin, but upstream has no ref" in text
    assert "Beta:" not in text
    assert "origin is" not in text
    assert "2 repo(s) checked; 1 with findings" in text


def test_reconcile_report_on_an_empty_workspace(tmp_path):
    st = s(tmp_path, protected=())
    lines = doctor.reconcile_report(st)
    assert lines[-1].strip() == "0 repo(s) checked; 0 with findings"


def test_the_queue_mcp_endpoint_beside_each_hub_is_probed(tmp_path, monkeypatch):
    """D1: `mailbox serve` runs the queue MCP on the hub's port + 1 (or [mailbox]
    mcp_port); doctor probes it with a bare GET and a dead listener is a warn with
    its own rule id, while the hub row stays independent."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    monkeypatch.setattr(doctor, "read_mcp_registration", lambda settings: None)
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789"])
    hub_probe = lambda hub: (True, "answers")
    mcp_probe = lambda url: (False, "unreachable (refused)")
    rows = doctor.mailbox_checks(st, hub_probe, mcp_probe)
    found = {msg: ok for ok, msg in rows}
    assert found["mailbox hub http://100.64.10.1:8789: answers"] is True
    assert found["queue mcp endpoint http://100.64.10.1:8790/mcp: unreachable (refused)"] is False
    assert doctor.severity(False, "queue mcp endpoint http://x:8790/mcp: unreachable") == "warn"
    # a fake hub probe with no MCP probe is reused for the endpoint: no network in tests
    rows = doctor.mailbox_checks(st, lambda url: (True, "answers"))
    assert any(msg.startswith("queue mcp endpoint") and ok for ok, msg in rows)


def test_the_mcp_probe_row_skips_when_no_probe_token_exists(tmp_path):
    """MCP_Compat_2: behind the bare-GET endpoint row, a real client probe runs
    when <state_dir>/identity/probe.token exists — and reports 'skipped' (ok) when
    it does not."""
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789"])
    rows = doctor.mailbox_checks(st, lambda hub: (True, "answers"))
    url = "http://100.64.10.1:8790/mcp"
    assert (True, f"mcp probe: {url} skipped - no probe token") in rows


def test_the_mcp_probe_row_counts_what_the_client_saw(tmp_path):
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789"])
    url = "http://100.64.10.1:8790/mcp"
    (st.state_dir / "identity").mkdir(parents=True)
    (st.state_dir / "identity" / "probe.token").write_text("probe-token\n", encoding="utf-8")
    seen = []
    good = SimpleNamespace(tools=["whoami", "approve_directive"],
                           resources=["agentflow://session/brief"],
                           resource_templates=["agentflow://queue/{repo}",
                                               "agentflow://mailbox/{entity}"],
                           prompts=["beat"], errors=[])
    rows = doctor.mailbox_checks(
        st, lambda hub: (True, "answers"),
        client_probe=lambda u, t: (seen.append((u, t)), good)[1])
    assert (True, f"mcp probe: {url} tools=2 resources=3 prompts=1") in rows
    assert seen == [(url, "probe-token")]        # the file's token reached the probe, never printed


def test_the_mcp_probe_row_warns_with_the_first_probe_error(tmp_path):
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789"])
    url = "http://100.64.10.1:8790/mcp"
    (st.state_dir / "identity").mkdir(parents=True)
    (st.state_dir / "identity" / "probe.token").write_text("probe-token\n", encoding="utf-8")
    bad = SimpleNamespace(tools=None, resources=None, resource_templates=None,
                          prompts=None, errors=["connect: refused"])
    rows = doctor.mailbox_checks(st, lambda hub: (True, "answers"),
                                 client_probe=lambda u, t: bad)
    assert (False, f"mcp probe: {url}: connect: refused") in rows
    assert doctor.severity(False, f"mcp probe: {url}: connect: refused") == "warn"


# --- the shared verify-request ledger row (docs/VERIFY.md) -------------------------


def _req_ledger(records=()):
    """A fake verify/requests.jsonl ledger: read-only is all the row needs."""
    class L:
        def read(self):
            return list(records)
    return L()


def _open_request(rid, at, **extra):
    return {"type": "request", "id": rid, "repo": "work", "branch": "feat",
            "sha": "a" * 40, "requester": "devin", "requested_at": at,
            "min_free_ram_gb": 6.0, **extra}


def test_verify_requests_row_counts_open_and_ages_the_oldest(tmp_path):
    st = s(tmp_path)
    st.verify = {"accept_requests": True}
    st.limits = SimpleNamespace(min_free_ram_gb=4.0)
    rows = doctor.verify_request_checks(
        st, free_ram=lambda: 16.0,
        now=datetime(2026, 1, 1, 3, 0, tzinfo=timezone.utc),
        ledger=_req_ledger([
            _open_request("vr-2", "2026-01-01T01:00:00+00:00"),
            _open_request("vr-1", "2026-01-01T00:00:00+00:00"),
            _open_request("vr-3", "2025-12-01T00:00:00+00:00"),
            {"type": "claim", "id": "vr-3", "install": "tower"},
        ]))
    assert rows == [(True, "verify requests: 2 open, oldest 3h, this install "
                          "accepts=True free=16 GB floor=4 GB"),
                    (True, "verify: no measured footprint on this install for "
                           "AgentFlow/full - the tier floor (3 GB) sizes the "
                           "lane")]


def test_verify_requests_row_when_nothing_is_open(tmp_path):
    st = s(tmp_path)
    st.verify = {"accept_requests": True}
    st.limits = SimpleNamespace(min_free_ram_gb=4.0)
    rows = doctor.verify_request_checks(st, free_ram=lambda: 10.0,
                                        ledger=_req_ledger())
    assert rows == [(True, "verify requests: 0 open, oldest -, this install "
                          "accepts=True free=10 GB floor=4 GB"),
                    (True, "verify: no measured footprint on this install for "
                           "AgentFlow/full - the tier floor (3 GB) sizes the "
                           "lane")]


def test_verify_footprint_note_drops_once_this_install_has_measured(tmp_path):
    st = s(tmp_path)                                     # s() names it tower-b
    st.verify = {"accept_requests": True}
    st.limits = SimpleNamespace(min_free_ram_gb=4.0)
    rows = doctor.verify_request_checks(
        st, free_ram=lambda: 10.0,
        ledger=_req_ledger([
            {"type": "result", "repo": "AgentFlow", "tier": "full",
             "install": "tower-b", "used_ram_gb": 5.8},
            {"type": "result", "repo": "AgentFlow", "tier": "full",
             "install": "tower", "used_ram_gb": 6.4},   # a peer's: not this install's
        ]))
    assert rows == [(True, "verify requests: 0 open, oldest -, this install "
                          "accepts=True free=10 GB floor=4 GB")]


def test_verify_requests_row_marks_an_install_that_does_not_accept(tmp_path):
    st = s(tmp_path)
    st.verify = {"accept_requests": False}
    st.limits = SimpleNamespace(min_free_ram_gb=8.0)
    rows = doctor.verify_request_checks(
        st, free_ram=lambda: 16.0,
        ledger=_req_ledger([_open_request("vr-1", "2026-01-01T00:00:00+00:00")]))
    ok, text = rows[0]
    assert ok and "1 open" in text and "accepts=False" in text
    assert "free=16 GB floor=8 GB" in text


def test_verify_requests_row_says_so_without_a_relay(tmp_path, monkeypatch):
    from agentflow_loop import verify_lane
    monkeypatch.setattr(verify_lane, "default_ledger", lambda settings=None: None)
    st = s(tmp_path)
    st.limits = SimpleNamespace(min_free_ram_gb=4.0)
    rows = doctor.verify_request_checks(st, free_ram=lambda: 8.0)
    ok, text = rows[0]
    assert ok and "no shared ledger" in text and "accepts=False" in text


def test_verify_requests_row_survives_an_unreadable_ledger(tmp_path):
    class Broken:
        def read(self):
            raise RuntimeError("relay fetch failed")
    st = s(tmp_path)
    st.limits = SimpleNamespace(min_free_ram_gb=4.0)
    ok, text = doctor.verify_request_checks(st, free_ram=lambda: 8.0,
                                            ledger=Broken())[0]
    assert ok and "unreadable" in text and "accepts=False" in text


def test_verify_requests_row_stays_ok_so_all_green_holds(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    rows = doctor.checks(st, mcp_registration=lambda: registration(st),
                         statusline_settings_path=healthy_statusline(tmp_path, st))
    verify_rows = [t for ok_, t in rows if t.startswith("verify requests:")]
    assert len(verify_rows) == 1
    assert all(ok for ok, _ in rows)


# --- install-config drift across the collective (Install_Config_Consistency) --
#
# install_config_checks compares this install's effective matrix knobs against
# each peer's published `config` block through the peers.cached seam - no
# network in tests. Drift is a flag, never a fail.


def _ic_settings(tmp_path, **kw):
    st = s(tmp_path, name="personal-laptop")
    st.collective = {"peers": [{"install": "tower-b", "repo": "r/af",
                                "ref": "status/tower-b"}]}
    st.verify = {}
    for k, v in kw.items():
        setattr(st, k, v)
    return st


def _ic_peer(tmp_path, st, *, install="tower-b", doc_extra=None, **knob_over):
    """A peers.cached entry whose config block is this install's own resolved
    block with `knob_over` applied - matrix_version matches by construction."""
    from agentflow_loop import config_matrix
    block = config_matrix.build_block(st)
    block["knobs"].update(knob_over)
    doc = {"install": install,
           "updated_at": datetime.now().isoformat(),
           "config": block}
    doc.update(doc_extra or {})
    return {"install": install, "doc": doc, "error": "",
            "fetched_at": datetime.now().isoformat()}


def _ic_cached(entries):
    return lambda settings, now: list(entries)


def test_install_config_no_peers_is_one_ok_row(tmp_path):
    st = s(tmp_path)
    st.collective = {}
    rows = doctor.install_config_checks(st)
    assert rows == [(True, "install config: no collective peers — nothing to compare")]


def test_install_config_expect_same_drift_warns_with_both_values(tmp_path):
    st = _ic_settings(tmp_path)                      # local: the 1800 default
    entry = _ic_peer(tmp_path, st, **{"verify.recipes.AgentFlow.timeout_s": 5400})
    rows = doctor.install_config_checks(st, peers_cached=_ic_cached([entry]))
    warns = [t for ok, t in rows if not ok]
    # the row names the knob, both installs and both values
    assert warns == ["install config: verify.recipes.AgentFlow.timeout_s differs — "
                     "personal-laptop 1800, tower-b 5400 (expect_same)"]


def test_install_config_expected_differs_never_warns(tmp_path):
    st = _ic_settings(tmp_path, kill=SimpleNamespace(enabled=False))
    entry = _ic_peer(tmp_path, st, **{"kill.enabled": True,
                                      "queue.prefer": "sha256:999999999999"})
    rows = doctor.install_config_checks(st, peers_cached=_ic_cached([entry]))
    assert all(ok for ok, _ in rows)
    assert rows[-1][1].startswith("install config:") and "per-install knobs" in rows[-1][1]


def test_install_config_digest_drift_names_installs_never_values(tmp_path):
    st = _ic_settings(tmp_path)                      # no [mailbox]: relay resolves null
    entry = _ic_peer(tmp_path, st, **{"mailbox.relay": "sha256:abcd1234abcd"})
    rows = doctor.install_config_checks(st, peers_cached=_ic_cached([entry]))
    warns = [t for ok, t in rows if not ok]
    assert warns == ["install config: mailbox.relay differs — "
                     f"{st.name} vs tower-b (digests, values not published)"]
    assert "abcd1234abcd" not in warns[0]


def test_install_config_stale_peer_is_skipped_not_flagged(tmp_path):
    st = _ic_settings(tmp_path)
    entry = _ic_peer(tmp_path, st, **{"verify.recipes.AgentFlow.timeout_s": 5400})
    entry["doc"]["updated_at"] = (datetime.now() - timedelta(minutes=45)).isoformat()
    rows = doctor.install_config_checks(st, peers_cached=_ic_cached([entry]))
    assert all(ok for ok, _ in rows)
    assert any("tower-b skipped" in t for _, t in rows)


def test_install_config_peer_without_a_block_is_informational(tmp_path):
    st = _ic_settings(tmp_path)
    entry = _ic_peer(tmp_path, st)
    del entry["doc"]["config"]
    rows = doctor.install_config_checks(st, peers_cached=_ic_cached([entry]))
    assert all(ok for ok, _ in rows)
    assert any("tower-b status doc has no config block (older code)" in t
               for _, t in rows)


def test_install_config_matrix_version_mismatch_limits_to_shared_keys(tmp_path):
    st = _ic_settings(tmp_path)
    entry = _ic_peer(tmp_path, st, **{"verify.recipes.AgentFlow.timeout_s": 5400})
    entry["doc"]["config"]["matrix_version"] = "deadbeefcafe"
    knobs = entry["doc"]["config"]["knobs"]
    entry["doc"]["config"]["knobs"] = {
        "verify.recipes.AgentFlow.timeout_s": knobs["verify.recipes.AgentFlow.timeout_s"]}
    rows = doctor.install_config_checks(st, peers_cached=_ic_cached([entry]))
    texts = [t for _, t in rows]
    assert any("publishes under matrix deadbeefcafe" in t
               and "limited to shared keys" in t for t in texts)
    # the shared knob still compares - and still warns on divergence
    assert any("verify.recipes.AgentFlow.timeout_s differs" in t for t in texts)


def test_install_config_unreadable_peer_doc_reports_a_count(tmp_path):
    st = _ic_settings(tmp_path)
    entries = [{"install": "tower-b", "doc": None, "error": "not reachable",
                "fetched_at": datetime.now().isoformat()}]
    rows = doctor.install_config_checks(st, peers_cached=_ic_cached(entries))
    assert all(ok for ok, _ in rows)
    assert any("1 peer doc(s) unreadable" in t for _, t in rows)
    assert not any("not reachable" in t for _, t in rows)


def test_install_config_prefix_classifies_warn_never_fail():
    msg = "install config: queue.max_depth differs — laptop 2, tower-b 5 (expect_same)"
    assert doctor._classify(msg, 1)[:2] == ("install_config.drift", "warn")
    assert doctor.severity(False, msg) == "warn"


def test_install_config_row_joins_checks_and_stays_ok(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    rows = doctor.checks(st, mcp_registration=lambda: registration(st),
                         statusline_settings_path=healthy_statusline(tmp_path, st))
    assert [t for t in (m for _, m in rows) if t.startswith("install config:")] \
        == ["install config: no collective peers — nothing to compare"]
    assert all(ok for ok, _ in rows)


# --- the beat's read-only permission allowlist (Beat_Read_Allowlist_Directive) -
#
# Doctor counts the template's read rules present in <workspace>/.claude/
# settings.json - the file `agentflow setup` merges. s() seeds the full list,
# so a healthy fixture reports n/n; these tests write partial, absent and
# corrupt states by hand.


def test_beat_allowlist_row_counts_every_rule_present(tmp_path):
    from agentflow_loop import setup
    st = s(tmp_path)                                     # s() seeds the full list
    rules = setup.beat_allowlist_rules()
    ok, msg = doctor.beat_allowlist_checks(st)[0]
    path = st.workspace / ".claude" / "settings.json"
    assert ok and msg == f"beat allowlist: {len(rules)}/{len(rules)} " \
                         f"read rules present in {path}"


def test_beat_allowlist_row_warns_and_names_the_fix_when_rules_are_missing(tmp_path):
    from agentflow_loop import setup
    st = s(tmp_path)
    path = st.workspace / ".claude" / "settings.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["permissions"]["allow"] = data["permissions"]["allow"][:5]
    path.write_text(json.dumps(data), encoding="utf-8")
    ok, msg = doctor.beat_allowlist_checks(st)[0]
    assert not ok
    assert msg == (f"beat allowlist: 5/{len(setup.beat_allowlist_rules())} "
                   f"read rules present in {path} - run `agentflow setup --allowlist`")


def test_beat_allowlist_row_reports_zero_when_the_file_is_absent(tmp_path):
    st = SimpleNamespace(workspace=tmp_path / "no-ws", state_dir=tmp_path / "state")
    ok, msg = doctor.beat_allowlist_checks(st)[0]
    assert not ok
    assert msg.startswith("beat allowlist: 0/")
    assert "agentflow setup --allowlist" in msg


def test_beat_allowlist_row_on_an_unreadable_settings_file(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{ not json", encoding="utf-8")
    ok, msg = doctor.beat_allowlist_checks(s(tmp_path), settings_path=path)[0]
    assert not ok and "unreadable" in msg and "agentflow setup --allowlist" in msg


def test_beat_allowlist_rows_classify_as_a_warn_with_the_fix():
    check_id, severity, hint = doctor._classify(
        "beat allowlist: 5/19 read rules present in x - run `agentflow setup --allowlist`", 1)
    assert (check_id, severity) == ("beat_allowlist.rules", "warn")
    assert "agentflow setup --allowlist" in hint


def test_checks_reports_the_allowlist_row(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    rows = [(ok, m) for ok, m in results if m.startswith("beat allowlist:")]
    assert len(rows) == 1 and rows[0][0] is True


def test_checks_allowlist_row_warns_when_a_rule_is_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    path = st.workspace / ".claude" / "settings.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["permissions"]["allow"].pop()
    path.write_text(json.dumps(data), encoding="utf-8")
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    rows = [(ok, m) for ok, m in results if m.startswith("beat allowlist:")]
    assert len(rows) == 1 and rows[0][0] is False
    assert "agentflow setup --allowlist" in rows[0][1]

# --- the live-checkout guard (Live_Checkout_Guard_Directive) ---------------------
#
# checks()/findings() callers see the autouse fixture's healthy stub (this
# checkout is on a directive branch, not main - real git here is the off-main
# case, which would turn every all-green test red). These tests drive the real
# live_checkout_checks - bound at import time above, before the patch - through
# its repos/git seams.


def live_repo(tmp_path, guarded=True):
    """A checkout dir: `guarded` puts the hook file under .githooks."""
    repo = tmp_path / "Live"
    if guarded:
        (repo / ".githooks").mkdir(parents=True)
        (repo / ".githooks" / "reference-transaction").write_text("#!/bin/sh\n")
    else:
        repo.mkdir()
    return repo


def live_git(branch="main", behind="0", porcelain="", hooks_path=".githooks"):
    """A git seam answering as one checkout: `branch` on rev-parse, `behind`
    ahead-count, `porcelain` for status, `hooks_path` for core.hooksPath."""
    def git(repo, *args):
        if "--git-common-dir" in args:
            return 0, ".git"
        if "--abbrev-ref" in args:
            return 0, branch
        if "rev-list" in args:
            return 0, behind
        if "status" in args:
            return 0, porcelain
        if "core.hooksPath" in args:
            return (0, hooks_path) if hooks_path is not None else (1, "")
        return 0, ""
    return git


def test_live_checkout_on_main_with_the_guard_installed_is_green(tmp_path):
    repo = live_repo(tmp_path)
    out = live_checkout_checks(s(tmp_path), repos=[repo], git=live_git())
    assert out == [(True, f"live checkout {repo}: on main"),
                   (True, f"stale initializing worktree lock {repo}: none"),
                   (True, f"live checkout guard {repo}: installed")]


def test_live_checkout_on_master_is_also_a_home_checkout(tmp_path):
    repo = live_repo(tmp_path)
    out = live_checkout_checks(s(tmp_path), repos=[repo], git=live_git(branch="master"))
    assert (True, f"live checkout {repo}: on master") in out


def write_initializing_lock(repo, name="agentflow-verify-dead", text="initializing\n",
                            age_seconds=0):
    lock = repo / ".git" / "worktrees" / name / "locked"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(text)
    if age_seconds:
        stamp = time.time() - age_seconds
        os.utime(lock, (stamp, stamp))
    return lock


def test_a_stale_initializing_worktree_lock_produces_the_new_doctor_row(tmp_path):
    repo = live_repo(tmp_path)
    lock = write_initializing_lock(repo, age_seconds=2 * 3600 + 30)
    rows = live_checkout_checks(s(tmp_path), repos=[repo], git=live_git())
    row = next((ok, msg) for ok, msg in rows
               if msg.startswith("stale initializing worktree lock "))
    assert row[0] is False
    assert str(lock) in row[1]
    assert "2h old" in row[1]
    assert "inspect or remove the dead worktree admin record" in row[1]


def test_age_text_counts_minutes_not_leftover_seconds():
    """`_age_text` once took divmod(rem, 3600)'s remainder (seconds) as minutes,
    printing 2h00m30s as `2h30m` and 4 minutes as `240m`."""
    assert doctor._age_text(240) == "4m"
    assert doctor._age_text(2 * 3600 + 30) == "2h"
    assert doctor._age_text(2 * 3600 + 13 * 60 + 59) == "2h13m"
    assert doctor._age_text(3 * 86400 + 5 * 3600 + 59) == "3d5h"


def test_a_fresh_or_non_initializing_lock_is_not_a_stale_lock_finding(tmp_path):
    repo = live_repo(tmp_path)
    write_initializing_lock(repo, name="fresh")
    write_initializing_lock(repo, name="locked-by-hand", text="locked for repair\n",
                            age_seconds=2 * 3600)
    rows = live_checkout_checks(s(tmp_path), repos=[repo], git=live_git())
    assert (True, f"stale initializing worktree lock {repo}: none") in rows


def test_live_checkout_off_main_names_the_branch_how_far_behind_and_dirty(tmp_path):
    repo = live_repo(tmp_path, guarded=False)
    git = live_git(branch="devin/dispatch-base-branch-collision", behind="4",
                   porcelain=" M service.py\n M test_service.py\n", hooks_path=None)
    out = live_checkout_checks(s(tmp_path), repos=[repo], git=git)
    assert (False, f"live checkout {repo}: on devin/dispatch-base-branch-collision, "
                   "not main/master (4 behind origin/main, dirty) - move the work to a "
                   "worktree") in out
    assert (False, f"live checkout guard {repo}: not installed - run agentflow hooks "
                   f"guard --repo {repo}") in out


def test_live_checkout_off_main_but_clean_reports_clean(tmp_path):
    """A configured hooksPath whose directory lacks the hook is still 'not
    installed' - the file is what counts."""
    repo = live_repo(tmp_path, guarded=False)
    out = live_checkout_checks(s(tmp_path), repos=[repo],
                               git=live_git(branch="devin/x", porcelain=""))
    assert (False, f"live checkout {repo}: on devin/x, not main/master "
                   "(0 behind origin/main, clean) - move the work to a worktree") in out
    assert (False, f"live checkout guard {repo}: not installed - run agentflow hooks "
                   f"guard --repo {repo}") in out


def test_live_checkout_rows_get_their_own_check_ids_not_fastpath_numbers():
    """Without _RULES entries these messages would classify as fastpath.N and
    shift the real fastpath findings' ids - pinned so that never slips back."""
    assert doctor._classify("live checkout X: on feat, not main/master", 1)[:2] == \
        ("live_checkout.branch", "fail")
    assert doctor._classify("stale initializing worktree lock X: y (2h old)", 1)[:2] == \
        ("live_checkout.stale_initializing_lock", "warn")
    assert doctor._classify("live checkout guard X: not installed", 1)[:2] == \
        ("live_checkout.guard", "warn")
    assert doctor._classify("live checkout: checks unreadable (x)", 1)[:2] == \
        ("live_checkout.checks", "warn")


def test_checks_surfaces_the_live_checkout_rows(tmp_path, monkeypatch):
    """checks() appends whatever live_checkout_checks reports - the autouse
    stub's canned lines prove the plumbing."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    msgs = [m for _, m in doctor.checks(
        st, mcp_registration=lambda: registration(st),
        statusline_settings_path=healthy_statusline(tmp_path, st))]
    assert "live checkout fixture: on main" in msgs
    assert "live checkout guard fixture: installed" in msgs


# ---- free lane (Smart Inventory §3.2/§4 case 3) -----------------------------------------


def _free_inventory(st, ids=("live/pick:free",), picks=None):
    doc = {"fetched_at": "2026-09-28T10:00:00",
           "providers": {"openrouter": {
               "models": [{"id": i, "free": True} for i in ids],
               "picks": picks or {"review": ids[0], "summarize": ids[0],
                                  "classify": ids[0]},
               "limits": {}}}}
    (st.state_dir / "free").mkdir(parents=True, exist_ok=True)
    (st.state_dir / "free" / "inventory.json").write_text(
        json.dumps(doc), encoding="utf-8")


def test_free_lane_vanished_slug_warns_and_names_the_pick(tmp_path, monkeypatch):
    """A configured slug absent from the refreshed inventory is a warn - the
    router falls back to the provider's pick meanwhile, so the message says so."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    st.free = {"providers": ["openrouter"], "models": {"openrouter": "old/gone:free"}}
    _free_inventory(st)
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    warned = [msg for ok, msg in results if not ok and "free lane" in msg]
    assert warned and "old/gone:free" in warned[0] and "live/pick:free" in warned[0]
    assert doctor.severity(False, warned[0]) == "warn"


def test_free_lane_present_slug_and_missing_inventory_are_clean(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    st.free = {"providers": ["openrouter"], "models": {"openrouter": "live/pick:free"}}
    _free_inventory(st)
    rows = doctor.free_checks(st)
    assert rows == [(True, "free lane: configured models present in inventory")]
    st2 = s(tmp_path / "noinv")
    st2.free = {"providers": ["openrouter"], "models": {"openrouter": "any/slug"}}
    rows2 = doctor.free_checks(st2)
    assert len(rows2) == 1 and rows2[0][0] and "no inventory yet" in rows2[0][1]


def test_free_lane_no_providers_adds_no_check(tmp_path):
    st = s(tmp_path)
    st.free = {}
    assert doctor.free_checks(st) == []


def test_free_limits_checks_names_providers_on_the_default_cap(tmp_path):
    """Absent [free.limits] fails closed on the built-in caps now, so doctor
    says which providers are riding a default - the cap is a choice, not a
    surprise. A configured cap and an explicit 0 both stay silent."""
    st = s(tmp_path)
    st.free = {"providers": ["openrouter", "gemini", "groq"],
               "limits": {"gemini_requests_per_day": 250,
                          "groq_tokens_per_day": 0}}
    rows = doctor.free_limits_checks(st)
    assert len(rows) == 1 and rows[0][0]
    assert rows[0][1].startswith("free lane limits:")
    assert "openrouter" in rows[0][1]
    assert "gemini" not in rows[0][1] and "groq" not in rows[0][1]
    st.free = {"providers": ["openrouter"],
               "limits": {"openrouter_requests_per_day": 50}}
    assert doctor.free_limits_checks(st) == []


def test_eval_free_checks_flags_refused_candidates(tmp_path):
    """The eval sweep's candidates filtered off the free lane are findings -
    the model that respawned a paid gemini slug gets named (2026-09-29: the
    sweep spawned aider:gemini/gemini-pro-latest all evening). Restored after
    the free-provider-routing change: candidates are now the configured
    [free] code_models / [free.models] slugs, no longer the inventory's
    per-kind picks (the inventory is ignored below), so the refused entry
    arrives as a configured code model whose provider is off the lane while
    the kept one is left unflagged."""
    st = s(tmp_path)
    st.free = {"providers": ["openrouter"],
               "models": {"gemini": "gemini-3.8-flash"},
               "code_models": ["gemini/gemini-pro-latest", "openrouter/x:free"]}
    doc = {"fetched_at": "2026-09-29T10:00:00",
           "providers": {
               "gemini": {"models": [], "limits": {},
                          "picks": {"review": "gemini-pro-latest"}},
               "openrouter": {"models": [], "limits": {},
                              "picks": {"review": "x:free"}}}}
    (st.state_dir / "free").mkdir(parents=True, exist_ok=True)
    (st.state_dir / "free" / "inventory.json").write_text(
        json.dumps(doc), encoding="utf-8")
    rows = doctor.eval_free_checks(st)
    assert rows == [(False, "free lane: eval model 'gemini/gemini-pro-latest' "
                            "refused - not on the free-lane list")]


def test_eval_free_checks_refuses_explicit_paid_model(tmp_path):
    """An explicit [free] code_models entry naming a paid-only model whose
    provider is off the lane is still refused and named - the 2026-09-29
    billing-loop guard stays covered now that eval candidates come from the
    configured [free.models] slugs, not inventory picks."""
    st = s(tmp_path)
    st.free = {"providers": ["openrouter"],
               "models": {"gemini": "gemini-3.8-flash"},
               "code_models": ["gemini/gemini-pro-latest"]}
    rows = doctor.eval_free_checks(st)
    assert rows == [(False, "free lane: eval model 'gemini/gemini-pro-latest' "
                            "refused - not on the free-lane list")]
    assert doctor.severity(False, rows[0][1]) == "warn"


def test_eval_free_checks_clean_when_every_candidate_is_free(tmp_path):
    st = s(tmp_path)
    st.free = {"code_models": ["groq/qwen/qwen3.8-27b"]}
    assert doctor.eval_free_checks(st) == \
        [(True, "free lane: eval models are on the free list")]


def test_eval_free_checks_is_silent_with_no_candidates(tmp_path):
    st = s(tmp_path)
    st.free = {}
    assert doctor.eval_free_checks(st) == []


# --- autopilot records (Autopilot_Mode_Directive, phase 1) ---------------------


def test_an_autopilot_checks_failure_is_swallowed_by_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    monkeypatch.setattr(doctor, "autopilot_checks", lambda *a, **kw: 1 / 0)
    st = s(tmp_path)
    msgs = [m for _, m in doctor.checks(
        st, mcp_registration=lambda: registration(st),
        statusline_settings_path=healthy_statusline(tmp_path, st))]
    assert any(m.startswith("autopilot: checks unreadable") for m in msgs)


def test_autopilot_lines_get_their_own_check_ids_not_fastpath_numbers():
    """Same pin as the gaming lines: without _RULES entries these would be
    classified fastpath.N and shift the real fastpath findings' ids."""
    assert doctor._classify("autopilot: off (no records)", 1)[0] == "autopilot.record"
    assert doctor._classify("autopilot: x.toml did not verify (unsigned)", 1)[:2] == \
        ("autopilot.record", "warn")
    assert doctor._classify("autopilot: checks unreadable (x)", 1)[:2] == \
        ("autopilot.checks", "warn")
# --- the hub proves the code it serves (Hub_And_MCP_Staleness 3.1) -------------


def _hub_git(head="d" * 40, count="0"):
    """A git seam for _hub_staleness_row: rev-parse HEAD -> head, rev-list -> count."""
    def git(repo, *args):
        if args[:2] == ("rev-parse", "HEAD"):
            return 0, head + "\n"
        if args[:1] == ("rev-list",):
            return 0, count
        raise AssertionError(f"unexpected git call: {args}")
    return git


def test_a_hub_serving_the_disk_head_passes(tmp_path):
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789"])
    rows = doctor.mailbox_checks(
        st, lambda hub: (True, "answers", {"code_commit": "d" * 40}),
        mcp_probe=lambda url: (True, "answers"), git=_hub_git(head="d" * 40))
    hits = [(ok, m) for ok, m in rows if "serving" in m]
    assert hits == [(True, "mailbox hub http://100.64.10.1:8789: "
                     "serving dddddddddd (current)")]


def test_a_hub_serving_older_hub_code_fails_with_the_gap(tmp_path):
    """The 2026-09-28 laptop incident: the hub answered /health while serving
    code a day old. The row names both shas, the count, and the fix."""
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789"])
    rows = doctor.mailbox_checks(
        st, lambda hub: (True, "answers", {"code_commit": "a" * 40}),
        mcp_probe=lambda url: (True, "answers"),
        git=_hub_git(head="d" * 40, count="3"))
    hits = [r for r in rows if r[0] is False and "hub serving" in r[1]]
    assert len(hits) == 1
    assert "mailbox hub http://100.64.10.1:8789: hub serving aaaaaaaaaa, disk " \
           "dddddddddd: 3 hub commits behind, restart the Mailbox task" == hits[0][1]
    assert doctor.severity(False, hits[0][1]) == "warn"


def test_a_hub_behind_only_on_unrelated_code_is_not_stale(tmp_path):
    """Whole-HEAD drift is constant (queue status writes commit on main); only
    commits under the hub paths (mailbox*/entity_*/identity*) count."""
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789"])
    rows = doctor.mailbox_checks(
        st, lambda hub: (True, "answers", {"code_commit": "a" * 40}),
        mcp_probe=lambda url: (True, "answers"), git=_hub_git(head="d" * 40))
    assert [r for r in rows if r[0] is False and "hub serving" in r[1]] == []
    assert any("no hub code drift" in m for ok, m in rows)


def test_a_hub_with_no_code_commit_gets_no_staleness_row(tmp_path):
    """A hub older than this check (bare {"ok": true}) still answers - unknown,
    not a fail."""
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789"])
    rows = doctor.mailbox_checks(
        st, lambda hub: (True, "answers", {"ok": True}),
        mcp_probe=lambda url: (True, "answers"), git=lambda repo, *a: 1 / 0)
    assert [m for ok, m in rows if "serving" in m] == []


def test_an_unconfirmed_hub_restart_update_recorded_shows_in_doctor(tmp_path):
    """3.2's other half: update.run leaves the sha it could not confirm in
    levels.json; doctor keeps the row up until a confirmed restart clears it."""
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789"])
    st.state_dir.mkdir(parents=True)
    (st.state_dir / "levels.json").write_text(
        json.dumps({"update": {"hub_restart_unconfirmed": "e" * 40}}),
        encoding="utf-8")
    rows = doctor.mailbox_checks(st, lambda hub: (False, "unreachable (refused)"))
    hits = [m for ok, m in rows if ok is False and "restart unconfirmed" in m]
    assert len(hits) == 1 and "eeeeeeeeee" in hits[0]
    assert "restart the AgentFlow Mailbox task" in hits[0]


def test_a_paused_update_after_a_canonical_rewrite_shows_in_doctor_with_the_fix(tmp_path):
    """update.run refuses a canonical main that does not descend from its
    last-known head (levels.json update.diverged_at). Without this row that is
    one notification and then a silent stall."""
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789"])
    st.state_dir.mkdir(parents=True)
    (st.state_dir / "levels.json").write_text(
        json.dumps({"update": {"diverged_at": "d" * 40}}), encoding="utf-8")
    rows = doctor.mailbox_checks(st, lambda hub: (False, "unreachable (refused)"))
    hits = [m for ok, m in rows if ok is False and m.startswith("update: canonical main diverged")]
    assert len(hits) == 1 and "dddddddddd" in hits[0]
    assert f"New-Item -ItemType File '{st.state_dir / 'update-reset-canonical'}'" in hits[0]
    assert doctor._classify(hits[0], 1)[:2] == ("update.canonical_diverged", "fail")
    (st.state_dir / "levels.json").write_text(json.dumps({"update": {}}), encoding="utf-8")
    rows = doctor.mailbox_checks(st, lambda hub: (False, "unreachable (refused)"))
    assert not [m for ok, m in rows if m.startswith("update: canonical main diverged")]


def test_the_grace_and_strict_off_rows_get_their_own_check_ids():
    """Same trap as the gaming/failover lines: without _RULES entries both new
    rows classify fastpath.N and would shift the real fastpath findings' ids."""
    assert doctor._classify("fastpath: rotated token still accepted for 22h - "
                            "confirm every peer switched", 1)[:2] == \
        ("fastpath_grace.prev_window", "warn")
    assert doctor._classify("mailbox: strict off - unsigned mail from signing "
                            "peers is delivered", 1)[:2] == ("mailbox.strict", "warn")


# --- the stale queue-MCP row names the commits it misses (3.3) ------------------


def _queue_missing_git(log="", names=""):
    """A git seam for _queue_missing: rev-list --before -> the base commit, log ->
    the missing-commit lines, diff --name-only -> the server-code touch check."""
    def git(repo, *args):
        if args[:1] == ("rev-list",):
            return 0, "base111\n"
        if args[:1] == ("log",):
            return 0, log
        if args[:1] == ("diff",):
            return 0, names
        raise AssertionError(f"unexpected git call: {args}")
    return git


def test_the_stale_row_names_the_missing_commits_and_marks_urgency(tmp_path):
    """A missing commit touching server.py/service.py/queue_block.py means the
    tools clients see actually changed: reconnect matters now."""
    procs = [server_proc(r"C:\Github\AgentFlow")]
    git = _queue_missing_git(log="c1 first fix\nc2 second fix\n",
                             names="packages/queue/directive_queue_mcp/server.py\n")
    out = doctor.stale_queue_server_checks(
        s(tmp_path), lister=lambda: procs,
        proc_started=lambda pid: 1000.0, queue_head_at=2000, git=git)
    assert len(out) == 1 and out[0][0] is False
    assert "missing: c1 first fix; c2 second fix" in out[0][1]
    assert "reconnect matters now" in out[0][1]


def test_the_stale_row_says_when_convenient_for_unrelated_drift(tmp_path):
    procs = [server_proc(r"C:\Github\AgentFlow")]
    git = _queue_missing_git(log="c9 queue status\n", names="")
    out = doctor.stale_queue_server_checks(
        s(tmp_path), lister=lambda: procs,
        proc_started=lambda pid: 1000.0, queue_head_at=2000, git=git)
    assert "missing: c9 queue status" in out[0][1]
    assert "reconnect when convenient" in out[0][1]


def test_the_missing_commit_list_caps_at_five(tmp_path):
    procs = [server_proc(r"C:\Github\AgentFlow")]
    log = "".join(f"c{i} commit {i}\n" for i in range(8))
    git = _queue_missing_git(log=log, names="")
    out = doctor.stale_queue_server_checks(
        s(tmp_path), lister=lambda: procs,
        proc_started=lambda pid: 1000.0, queue_head_at=2000, git=git)
    assert "c4 commit 4 +3 more" in out[0][1]
    assert "c7 commit 7" not in out[0][1]


def test_a_git_that_cannot_answer_leaves_the_plain_row(tmp_path):
    """An unreadable rev-list is an honest unknown: the row stays as it was."""
    procs = [server_proc(r"C:\Github\AgentFlow")]
    git = lambda repo, *args: (1, "")
    out = doctor.stale_queue_server_checks(
        s(tmp_path), lister=lambda: procs,
        proc_started=lambda pid: 1000.0, queue_head_at=2000, git=git)
    assert len(out) == 1 and "missing:" not in out[0][1]
    assert "predates the newest packages/queue commit" in out[0][1]


# --- the stale row names the overseer driver when it owns the server ----------


def _driver_state(st, acp_pid):
    """overseer-driver.json carrying the driver's `devin acp` child pid."""
    st.state_dir.mkdir(parents=True, exist_ok=True)
    (st.state_dir / "overseer-driver.json").write_text(
        json.dumps({"acp_pid": acp_pid}), encoding="utf-8")


def test_a_stale_server_parented_to_the_overseer_driver_names_the_respawn(tmp_path):
    """The driver's devin acp spawned this server: there is no /mcp to run by
    hand - the row says the reload comes with the driver's next session
    respawn. No process is ever signaled."""
    st = s(tmp_path)
    _driver_state(st, acp_pid=42)
    procs = [server_proc(r"C:\Github\AgentFlow", pid=10, parent=42)]
    out = doctor.stale_queue_server_checks(
        st, lister=lambda: procs,
        proc_started=lambda pid: 1000.0, queue_head_at=2000,
        git=lambda repo, *a: (1, ""))
    assert len(out) == 1 and out[0][0] is False
    assert "overseer driver's devin acp" in out[0][1]
    assert "respawns its session" in out[0][1]
    assert "/mcp" not in out[0][1]


def test_other_parents_keep_the_manual_mcp_hint(tmp_path):
    st = s(tmp_path)
    _driver_state(st, acp_pid=42)
    procs = [server_proc(r"C:\Github\AgentFlow", pid=10, parent=7)]
    out = doctor.stale_queue_server_checks(
        st, lister=lambda: procs,
        proc_started=lambda pid: 1000.0, queue_head_at=2000,
        git=lambda repo, *a: (1, ""))
    assert len(out) == 1
    assert "reconnect the queue MCP (/mcp in Claude Code)" in out[0][1]


def test_no_driver_state_keeps_the_manual_mcp_hint(tmp_path):
    """An install with no resident driver (no state file) has no owner to
    name - the row is exactly as before."""
    procs = [server_proc(r"C:\Github\AgentFlow", pid=10, parent=42)]
    out = doctor.stale_queue_server_checks(
        s(tmp_path), lister=lambda: procs,
        proc_started=lambda pid: 1000.0, queue_head_at=2000,
        git=lambda repo, *a: (1, ""))
    assert len(out) == 1
    assert "reconnect the queue MCP (/mcp in Claude Code)" in out[0][1]


# ---- [context] policy sanity (Context_Budget_Directive 3.2) ---------------------

def test_context_rows_skip_when_settings_carry_no_context(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)                                   # no .context attribute at all
    msgs = [m for _, m in doctor.checks(st, mcp_registration=lambda: registration(st))]
    assert not any(m.startswith("context:") for m in msgs)


def test_context_rows_ok_on_the_defaults(tmp_path, monkeypatch):
    from agentflow_loop.config import Context
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    st.context = Context()
    rows = [(ok, m) for ok, m in doctor.checks(
        st, mcp_registration=lambda: registration(st)) if m.startswith("context:")]
    assert rows == [(True, "context: soft 120000, hard 180000"),
                    (True, "context: beat_max 12000")]


def test_context_hard_at_or_under_soft_is_a_warn(tmp_path, monkeypatch):
    from agentflow_loop.config import Context
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    st.context = Context(session_soft=180000, session_hard=120000)
    found = doctor.findings(st, mcp_registration=lambda: registration(st),
                            fastpath_checks=lambda s: [])
    row = next(f for f in found if f.check_id == "context.session_lines")
    assert row.severity == "warn"
    assert "session_hard (120000) <= session_soft (180000)" in row.message
    assert "session_hard" in row.fix_hint
    ids = [f.check_id for f in found]
    assert len(ids) == len(set(ids))            # the new rows own stable, unique ids


def test_context_beat_max_past_30k_is_a_warn(tmp_path, monkeypatch):
    from agentflow_loop.config import Context
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    st.context = Context(beat_max=40000)
    found = doctor.findings(st, mcp_registration=lambda: registration(st),
                            fastpath_checks=lambda s: [])
    row = next(f for f in found if f.check_id == "context.beat_max")
    assert row.severity == "warn"
    assert row.message == "context: beat_max 40000 > 30000 - the beat is meant to be the cheap one"


# --- antigravity (agy) lane --------------------------------------------------

def _agy_home(tmp_path, *, creds=True, trusted=None):
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    if creds:
        (home / ".gemini" / "oauth_creds.json").write_text('{"t": 1}', encoding="utf-8")
    if trusted is not None:
        (home / ".gemini" / "antigravity-cli" / "settings.json").write_text(
            json.dumps({"trustedWorkspaces": trusted}), encoding="utf-8")
    return home


def test_antigravity_absent_cli_is_informational(tmp_path):
    out = antigravity_checks(s(tmp_path), which=lambda c: None, home=_agy_home(tmp_path))
    assert all(ok for ok, _ in out)
    assert out[0][1] == "antigravity: cli absent (optional)"


def test_antigravity_missing_oauth_cache_fails_only_when_the_cli_is_present(tmp_path):
    home = _agy_home(tmp_path, creds=False)
    out = dict((m.split(";")[0], ok) for ok, m in
               antigravity_checks(s(tmp_path), which=lambda c: "/x/agy", home=home))
    assert out["antigravity: no cached oauth credentials"] is False


def test_checks_threads_home_to_the_antigravity_checks(tmp_path, monkeypatch):
    """Review A: checks() must not read the real ~/.gemini - its `home` reaches
    antigravity_checks, so a home without credentials is the one reported."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    bare = _agy_home(tmp_path, creds=False)
    msgs = [(ok, m) for ok, m in doctor.checks(
        st, mcp_registration=lambda: registration(st), which=lambda c: "x",
        statusline_settings_path=healthy_statusline(tmp_path, st), home=bare)
        if m.startswith("antigravity:")]
    assert (False, "antigravity: no cached oauth credentials; run `agy` once "
                   "interactively to sign in before dispatching to it") in msgs
    found = doctor.findings(st, mcp_registration=lambda: registration(st),
                            which=lambda c: "x", home=bare,
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    assert any(f.check_id == "antigravity.oauth" and f.severity == "warn" for f in found)


@pytest.mark.parametrize("trusted, covered", [
    (None, False),                              # no settings.json at all
    ([], False),
    (["{ws}"], True),                           # the workspace itself (ancestor)
    (["{ws}/.worktrees"], True),                # exact
    (["{ws}/.worktrees/Repo--x"], False),       # a single worktree is not the parent
    (["{ws}x"], False),                         # a sibling prefix is not an ancestor
])
def test_antigravity_trust_line_is_read_only_and_informational(tmp_path, trusted, covered):
    """Review D: one read-only line saying whether trustedWorkspaces covers
    <workspace>/.worktrees. Always ok - the file is never written."""
    st = s(tmp_path)
    entries = None if trusted is None else [t.format(ws=st.workspace) for t in trusted]
    home = _agy_home(tmp_path, trusted=entries)
    settings_file = home / ".gemini" / "antigravity-cli" / "settings.json"
    before = settings_file.read_bytes() if settings_file.exists() else None
    out = antigravity_checks(st, which=lambda c: "/x/agy", home=home)
    [line] = [(ok, m) for ok, m in out if "trusted" in m]
    assert line[0] is True and "read-only" in line[1]
    assert ("does not cover" not in line[1] and "not a trusted" not in line[1]) is covered
    after = settings_file.read_bytes() if settings_file.exists() else None
    assert before == after


def test_antigravity_lines_classify_to_their_own_ids():
    assert doctor._classify("antigravity: no cached oauth credentials; x", 1)[0] == \
        "antigravity.oauth"
    assert doctor._classify("antigravity: cli absent (optional)", 1)[0] == \
        "antigravity.checks"


# --- the silver export gate's last summary (Silver_D1) ------------------------


def test_silver_checks_reads_the_last_gate_summary(tmp_path):
    """`agentflow eval rows` writes <state_dir>/evals/gate-last.json; quarantined
    rows surface as a warn-level doctor finding until Robert reviews them, while
    no summary file at all is not a finding."""
    st = s(tmp_path)
    ev = st.state_dir / "evals"
    ev.mkdir(parents=True)
    (ev / "gate-last.json").write_text(json.dumps(
        {"quarantined": 2, "reasons": {"secret pattern (jwt)": 2},
         "at": "2026-09-27T16:00:00", "quarantine_file": "q.jsonl",
         "exported": 5, "rules": "2026-09-27.1"}), encoding="utf-8")
    out = doctor.silver_checks(st)
    assert len(out) == 1 and out[0][0] is False
    assert out[0][1].startswith("silver: 2 rows quarantined")
    assert "secret pattern (jwt) x2" in out[0][1]
    assert doctor.severity(False, out[0][1]) == "warn"
    (ev / "gate-last.json").unlink()
    assert doctor.silver_checks(st) == []


# ---- visible AgentFlow-owned windows (Headless Overseers directive) ----------------


def _win_setup(monkeypatch):
    monkeypatch.setattr(doctor, "_windows_host", lambda: True)


def test_visible_agent_windows_green_when_nothing_visible(tmp_path, monkeypatch):
    _win_setup(monkeypatch)
    st = s(tmp_path)
    out = doctor.visible_agent_windows(st, enum_windows=lambda: [],
                                       proc_list=lambda: [], last_runs=lambda: {})
    assert out == [(True, "visible agent windows: none")]


def test_a_window_on_a_recorded_run_pid_is_flagged(tmp_path, monkeypatch):
    _win_setup(monkeypatch)
    st = s(tmp_path)
    rows = [{"pid": 501, "ppid": 1, "name": "wt.exe", "cmd": "wt.exe"}]
    runs = {("AgentFlow", "X.md"): {"pid": 501}}
    out = doctor.visible_agent_windows(
        st, enum_windows=lambda: [(501, "Devin - AgentFlow")],
        proc_list=lambda: rows, last_runs=lambda: runs)
    assert len(out) == 1 and out[0][0] is False
    assert "wt" in out[0][1] and "501" in out[0][1]


def test_a_users_own_window_is_not_agentflow_owned(tmp_path, monkeypatch):
    _win_setup(monkeypatch)
    st = s(tmp_path)
    rows = [{"pid": 42, "ppid": 1, "name": "claude.exe", "cmd": "claude"}]
    out = doctor.visible_agent_windows(
        st, enum_windows=lambda: [(42, "claude")],
        proc_list=lambda: rows, last_runs=lambda: {})
    assert out == [(True, "visible agent windows: none")]


def test_a_child_window_of_an_owned_pid_is_flagged(tmp_path, monkeypatch):
    """conhost spawned under a run pid inherits ownership through the tree."""
    _win_setup(monkeypatch)
    st = s(tmp_path)
    rows = [{"pid": 700, "ppid": 1, "name": "cmd.exe", "cmd": "cmd /c dispatch"},
            {"pid": 701, "ppid": 700, "name": "conhost.exe", "cmd": "conhost"}]
    runs = {("AgentFlow", "X.md"): {"pid": 700}}
    out = doctor.visible_agent_windows(
        st, enum_windows=lambda: [(701, "C:/dispatch")],
        proc_list=lambda: rows, last_runs=lambda: runs)
    assert len(out) == 1 and out[0][0] is False and "conhost" in out[0][1]


def test_overseer_terminal_script_marks_its_window_agentflow(tmp_path, monkeypatch):
    """The scheduled interactive task is AgentFlow-owned even without a run record."""
    _win_setup(monkeypatch)
    st = s(tmp_path)
    rows = [{"pid": 900, "ppid": 1, "name": "powershell.exe",
             "cmd": "powershell -File scripts/overseer_terminal.ps1"}]
    out = doctor.visible_agent_windows(
        st, enum_windows=lambda: [(900, "overseer")],
        proc_list=lambda: rows, last_runs=lambda: {})
    assert len(out) == 1 and out[0][0] is False


def test_visible_agent_windows_appears_in_full_checks(tmp_path, monkeypatch):
    _win_setup(monkeypatch)
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    msgs = [m for _, m in doctor.checks(st)]
    assert "visible agent windows: none" in msgs


# --- identity findings (Smart_ID_Key_Revoke_Doctor §3.2) -----------------------------------

def _keys_repo(tmp_path, st, actors=()):
    """Publish st's fresh identity into tmp_path/repo's docs/identity, with the
    declared-actors file the signature path reads. Returns (repo, identity.Paths)."""
    from directive_queue_mcp import identity
    repo = tmp_path / "repo"
    p = identity.init(st.state_dir, st.name)
    identity.publish(p, repo)
    (repo / "docs" / "identity" / f"{st.name}.actors").write_text(
        "\n".join([st.name, *actors]) + "\n", encoding="utf-8")
    return repo, p


def _signed(st, p, text, actor=None, ago_h=0, mid=1, now=None):
    """A stored-message-shaped dict signed by st's signing key as `actor` (default the
    install name), `ago_h` hours behind `now`."""
    from directive_queue_mcp import identity
    now = now or datetime.now(timezone.utc)
    m = {"id": mid, "at": (now - timedelta(hours=ago_h)).isoformat(timespec="seconds"),
         "from": actor or st.name, "to": "all", "text": text}
    return {**m, "sig": identity.sign(identity.canonical(m), p.sign_key),
            "sigkey": st.name}


def _id_checks(st, repo, **kw):
    kw.setdefault("mail", lambda st_: [])
    kw.setdefault("refetch", lambda r: None)
    return doctor.identity_checks(st, repo=repo, **kw)


def test_identity_findings_are_quiet_on_a_healthy_install(tmp_path):
    """The expected key age comes from the sign.key mtime itself (floored at 0
    like doctor's own clamp), not a hard-coded "0d" - a literal rots if the
    fixture's clock and the filesystem's ever disagree."""
    st = s(tmp_path)
    repo, p = _keys_repo(tmp_path, st)
    rows = _id_checks(st, repo)
    age = max(0, int((datetime.now(timezone.utc).timestamp()
                    - p.sign_key.stat().st_mtime) // 86400))
    assert all(ok for ok, _ in rows)
    assert rows[0][1].startswith("identity:")
    assert any(m.startswith(f"identity signing key: {age}d old") for _, m in rows)
    assert any(m == "identity mail: 0 message(s) in the last 24h, none failed"
               for _, m in rows)


def test_identity_findings_flag_a_peer_key_change(tmp_path):
    """peer-seen.json remembers the fingerprint that last verified True; when the
    directory's chain tip is a different one the row names both."""
    from directive_queue_mcp import identity, peer_seen
    st = s(tmp_path)
    repo, _ = _keys_repo(tmp_path, st)
    other = identity.init(tmp_path / "other-state", "personal-laptop")
    identity.publish(other, repo)
    peer_seen.save_seen(st.state_dir, {"personal-laptop": {
        "fp": "deadbeefdeadbeef", "last_verified_at": "t"}})
    flagged = [m for ok, m in _id_checks(st, repo) if not ok]
    fp = identity.fingerprint(identity.load_sign_public(other.sign_pub)[0])
    assert flagged == [f"identity peer personal-laptop: signing key changed "
                       f"(last verified deadbeefdeadbeef, directory now {fp}) - "
                       "re-fetch docs/identity, then check its rotation.json "
                       "and personal-laptop.revoked"]


def test_identity_findings_flag_an_old_own_signing_key(tmp_path):
    """The [identity] rotate_days warning (default 30): a sign.key written 45 days
    ago nags toward `agentflow identity rotate`, a fresh one stays quiet."""
    st = s(tmp_path)
    repo, p = _keys_repo(tmp_path, st)
    stale = (datetime.now() - timedelta(days=45)).timestamp()
    os.utime(p.sign_key, (stale, stale))
    flagged = [m for ok, m in _id_checks(st, repo) if not ok]
    assert flagged == ["identity signing key: 45d old (rotate_days 30) - "
                       "run `agentflow identity rotate`"]


def test_identity_findings_flag_a_revoked_own_key(tmp_path):
    """This install's signing key revoked in the committed directory is its own
    finding - stronger than 'old': the key in state_dir cannot sign mail any more."""
    from directive_queue_mcp import revocation
    st = s(tmp_path)
    repo, _ = _keys_repo(tmp_path, st)
    revocation.revoke(repo, "tower-b", reason="compromised")
    flagged = [m for ok, m in _id_checks(st, repo) if not ok]
    assert len(flagged) == 1 and flagged[0].startswith(
        "identity signing key revoked ") and "compromised" in flagged[0]


def test_identity_findings_flag_an_undeclared_actor(tmp_path):
    """The 2026-09-26 devin-tower-overseer bug: mail signed by this install's key went
    out under a name docs/identity/tower-b.actors does not declare - the same
    message also lands in the bad-signature count, then both rows go quiet once the
    file declares it."""
    st = s(tmp_path)
    repo, p = _keys_repo(tmp_path, st)                       # declares tower-b only
    msg = _signed(st, p, "beat", actor="devin-tower-overseer")
    flagged = [m for ok, m in _id_checks(st, repo, mail=lambda st_: [msg]) if not ok]
    assert any(m.startswith("identity actor devin-tower-overseer:") and
               "docs/identity/tower-b.actors" in m for m in flagged)
    assert any(m.startswith("identity mail: 1 message(s) failed") and
               "not declared" in m for m in flagged)
    (repo / "docs" / "identity" / "tower-b.actors").write_text(
        "tower-b\ndevin-tower-overseer\n", encoding="utf-8")
    rows = _id_checks(st, repo, mail=lambda st_: [msg])
    assert all(ok for ok, _ in rows)           # declared: the same message verifies


def test_identity_findings_group_recent_bad_signatures_by_reason(tmp_path):
    """verified-false mail in the last 24h lands in one row grouped by
    verify_reason; a failure older than that is out of the window and quiet."""
    st = s(tmp_path)
    repo, p = _keys_repo(tmp_path, st, actors=["devin-tower-overseer"])
    now = datetime.now(timezone.utc)
    good = _signed(st, p, "ok", mid=1, now=now)
    tampered = {**_signed(st, p, "x", mid=2, now=now), "text": "edited"}
    spy = _signed(st, p, "hi", actor="mallory", mid=3, now=now)
    stale_bad = {**_signed(st, p, "y", mid=4, now=now), "text": "e",
                 "at": (now - timedelta(hours=30)).isoformat(timespec="seconds")}
    mail = [good, tampered, spy, stale_bad]
    flagged = [m for ok, m in _id_checks(st, repo, now=now, mail=lambda st_: mail)
               if not ok]
    mail_row = [m for m in flagged if m.startswith("identity mail:")]
    assert mail_row == ["identity mail: 2 message(s) failed verification in the "
                        "last 24h - actor 'mallory' not declared by 'tower-b' "
                        "(docs/identity/tower-b.actors) x1, bad signature: does "
                        "not authenticate at/from/to/text x1"]
    assert any(m.startswith("identity actor mallory:") for m in flagged)


def test_identity_findings_have_their_own_check_ids_not_fastpath_numbers():
    """Same trap as the gaming/failover lines: an unrecognised message classifies as
    fastpath.N and would shift the real fastpath findings' ids - pinned here."""
    assert doctor._classify("identity peer x: signing key changed", 1)[0] == \
        "identity.peer_changed"
    assert doctor._classify("identity signing key revoked 2026-09-29: x", 1)[0] == \
        "identity.key_revoked"
    assert doctor._classify("identity signing key: 45d old (rotate_days 30)", 1)[0] == \
        "identity.key_age"
    assert doctor._classify("identity actor x: y has mailed as it", 1)[0] == \
        "identity.actor_drift"
    assert doctor._classify("identity mail: 1 message(s) failed", 1)[0] == \
        "identity.bad_signatures"
    assert doctor._classify("identity findings: unreadable (x)", 1)[0] == \
        "identity.findings"


# --- [mailbox] proxy (Mailbox_Hub_Proxy_Directive) ------------------------------


def test_no_mailbox_proxy_row_without_a_proxy(tmp_path):
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789"])
    rows = doctor.mailbox_checks(st, lambda hub: (True, "answers"))
    assert not any(msg.startswith("mailbox proxy:") for _, msg in rows)


def test_a_configured_proxy_gets_a_warn_level_reachability_row(tmp_path, monkeypatch):
    """The hub probe goes through the proxy (the seam stands in for it - no network)
    and a `mailbox proxy:` row says whether <hub>/health answered through it."""
    hub = "http://100.64.10.1:8789"
    st = _with_mailbox(tmp_path, [hub])
    st.source.write_text(st.source.read_text(encoding="utf-8")
                         + 'proxy = "http://localhost:1056"\n', encoding="utf-8")
    rows = doctor.mailbox_checks(st, lambda h: (True, "answers via proxy http://localhost:1056"))
    assert (True, f"mailbox proxy: {hub}/health through http://localhost:1056: reachable") in rows
    rows = doctor.mailbox_checks(st, lambda h: (False, "unreachable (timed out)"))
    msg = f"mailbox proxy: {hub}/health through http://localhost:1056: not reachable - " \
          "unreachable (timed out)"
    assert (False, msg) in rows
    assert doctor.severity(False, msg) == "warn"
    assert doctor._classify(msg, 1)[0] == "mailbox.proxy"
    monkeypatch.setenv("AGENTFLOW_MAILBOX_PROXY", "http://env:8080")   # env wins, as for hub_url
    rows = doctor.mailbox_checks(st, lambda h: (True, "answers"))
    assert any(m.startswith(f"mailbox proxy: {hub}/health through http://env:8080") for _, m in rows)


def test_the_default_hub_probe_passes_the_proxy_to_the_client(tmp_path, monkeypatch):
    from directive_queue_mcp import mailbox_client
    seen = []
    monkeypatch.setattr(mailbox_client, "hub_health",
                        lambda hub, timeout, proxy: (seen.append((hub, proxy)), (True, "answers", {}))[1])
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789"])
    st.source.write_text(st.source.read_text(encoding="utf-8")
                         + 'proxy = "http://localhost:1056"\n', encoding="utf-8")
    doctor.mailbox_checks(st, mcp_probe=lambda url: (True, "answers"),
                          client_probe=lambda u, t: None)
    assert seen == [("http://100.64.10.1:8789", "http://localhost:1056")]


class _McpCapture(urllib.request.HTTPHandler):
    """tests_queue.test_mailbox_proxy.Capture's trick, local so this file runs
    alone: the real hub_opener (real _HubProxyHandler) with this handler as its
    http transport - records each request, answers 200. No socket opens."""

    def __init__(self):
        super().__init__()
        self.seen = []

    def http_open(self, req):
        import io
        import urllib.response
        from email.message import Message
        self.seen.append(req)
        resp = urllib.response.addinfourl(io.BytesIO(b"{}"), Message(),
                                          req.full_url, code=200)
        resp.msg = "OK"
        return resp


def test_the_queue_mcp_endpoint_probe_goes_through_the_proxy(tmp_path, monkeypatch):
    """With [mailbox] proxy set, the endpoint row's bare GET rides
    mailbox_client._open -> hub_opener, aimed at the MCP URL - and the row says
    'via proxy' the way hub_health's does. doctor._hub_probe is faked so the
    endpoint row exercises the real _mcp_probe."""
    from directive_queue_mcp import mailbox_client
    hub = "http://100.64.10.1:8789"
    url = "http://100.64.10.1:8790/mcp"
    cap, real = _McpCapture(), mailbox_client.hub_opener
    monkeypatch.setattr(mailbox_client, "hub_opener",
                        lambda proxy, *h: real(proxy, cap, *h))
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: pytest.fail("direct urlopen used with a proxy set"))
    monkeypatch.setattr(doctor, "_hub_probe", lambda h, p="": (True, "answers", {}))
    st = _with_mailbox(tmp_path, [hub])
    st.source.write_text(st.source.read_text(encoding="utf-8")
                         + 'proxy = "http://localhost:1056"\n', encoding="utf-8")
    rows = doctor.mailbox_checks(st, client_probe=lambda u, t: None)
    assert (True, f"queue mcp endpoint {url}: answers via proxy "
                  "http://localhost:1056 (http 200)") in rows
    (req,) = cap.seen
    assert req.host == "localhost:1056"          # the socket goes to the proxy
    assert req.selector == url                   # absolute-form: the MCP URL


def test_the_endpoint_probe_stays_direct_without_a_proxy(tmp_path, monkeypatch):
    """proxy unset: the endpoint GET is the same bare urlopen as before and no
    proxy opener is ever built."""
    import io
    import urllib.response
    from email.message import Message
    from directive_queue_mcp import mailbox_client
    seen = []

    def urlopen(req, timeout):
        seen.append((req.full_url, timeout))
        return urllib.response.addinfourl(io.BytesIO(b"{}"), Message(),
                                          req.full_url, code=200)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(mailbox_client, "hub_opener",
                        lambda *a: pytest.fail("proxy opener built"))
    monkeypatch.setattr(doctor, "_hub_probe", lambda h, p="": (True, "answers", {}))
    st = _with_mailbox(tmp_path, ["http://100.64.10.1:8789"])
    url = "http://100.64.10.1:8790/mcp"
    rows = doctor.mailbox_checks(st, client_probe=lambda u, t: None)
    assert (True, f"queue mcp endpoint {url}: answers (http 200)") in rows
    assert seen == [(url, 3)]


def test_the_default_client_probe_passes_the_proxy_to_mcp_probe(tmp_path, monkeypatch):
    """With [mailbox] proxy set and a probe token on disk, the `mcp probe` row's
    default probe calls mcp_probe.probe with the same proxy - the endpoint is
    hub-side traffic too."""
    from agentflow_loop import mcp_probe as probe_mod
    hub = "http://100.64.10.1:8789"
    url = "http://100.64.10.1:8790/mcp"
    st = _with_mailbox(tmp_path, [hub])
    st.source.write_text(st.source.read_text(encoding="utf-8")
                         + 'proxy = "http://localhost:1056"\n', encoding="utf-8")
    (st.state_dir / "identity").mkdir(parents=True)
    (st.state_dir / "identity" / "probe.token").write_text("probe-token\n",
                                                         encoding="utf-8")
    seen = []
    monkeypatch.setattr(probe_mod, "probe",
                        lambda u, **kw: seen.append((u, kw)) or SimpleNamespace(
                            errors=[], tools=[], resources=[],
                            resource_templates=[], prompts=[]))
    rows = doctor.mailbox_checks(st, lambda h: (True, "answers"),
                                 mcp_probe=lambda u: (True, "answers"))
    assert seen == [(url, {"token": "probe-token",
                           "proxy": "http://localhost:1056"})]
    assert (True, f"mcp probe: {url} tools=0 resources=0 prompts=0") in rows


# --- tailnet probes ride the same [mailbox] proxy (Doctor_Tailnet_Probes_Proxy) ----


def test_the_memory_probes_ride_the_proxy_for_a_tailnet_service(tmp_path, monkeypatch):
    """[memory] sse/mcp may name another install's tailnet address: with
    [mailbox] proxy set both rows open through mailbox_client._open ->
    hub_opener and say 'via proxy <p>' the way the hub row does."""
    from directive_queue_mcp import mailbox_client
    cap, real = _McpCapture(), mailbox_client.hub_opener
    monkeypatch.setattr(mailbox_client, "hub_opener",
                        lambda proxy, *h: real(proxy, cap, *h))
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda *a, **k: pytest.fail("direct urlopen used with a proxy set"))
    st = s(tmp_path)
    st.source = tmp_path / "agentflow.toml"
    st.source.write_text('[mailbox]\nproxy = "http://localhost:1056"\n',
                         encoding="utf-8")
    st.memory = {"port": 8007}
    st.memory_sse = "http://100.1.2.3:8007/sse"
    st.memory_mcp = "http://100.1.2.3:8007/mcp"
    msgs = doctor.memory_checks(st)
    assert (True, "memory service http://100.1.2.3:8007: answers via proxy "
                  "http://localhost:1056") in msgs
    assert (True, "memory mcp: http://100.1.2.3:8007/mcp answers via proxy "
                  "http://localhost:1056 (http 200)") in msgs
    assert [(req.host, req.selector) for req in cap.seen] == [
        ("localhost:1056", "http://100.1.2.3:8007/api/health"),
        ("localhost:1056", "http://100.1.2.3:8007/mcp")]


def test_the_memory_probes_stay_direct_for_loopback_even_with_a_proxy(tmp_path, monkeypatch):
    """The proxy exists for tailnet reachability - a 127.0.0.1 or localhost
    target keeps the bare urlopen even when [mailbox] proxy is set."""
    import io
    import urllib.response
    from email.message import Message
    from directive_queue_mcp import mailbox_client
    seen = []

    def urlopen(req, timeout):
        seen.append(req.full_url)
        return urllib.response.addinfourl(io.BytesIO(b'{"count": 3}'), Message(),
                                          req.full_url, code=200)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(mailbox_client, "hub_opener",
                        lambda *a: pytest.fail("proxy opener built for a loopback target"))
    st = s(tmp_path)
    st.source = tmp_path / "agentflow.toml"
    st.source.write_text('[mailbox]\nproxy = "http://localhost:1056"\n',
                         encoding="utf-8")
    st.memory = {"port": 8007}
    st.memory_sse = "http://127.0.0.1:8007/sse"
    st.memory_mcp = "http://localhost:8007/mcp"
    msgs = doctor.memory_checks(st)
    assert (True, "memory service http://127.0.0.1:8007: answers (3 memories)") in msgs
    assert (True, "memory mcp: http://localhost:8007/mcp answers (http 200)") in msgs
    assert seen == ["http://127.0.0.1:8007/api/health", "http://localhost:8007/mcp"]


def test_the_memory_probes_stay_byte_identical_without_a_proxy(tmp_path, monkeypatch):
    """proxy unset: the same bare urlopen as before - no 'via proxy' text, and
    no proxy opener is ever built."""
    import io
    import urllib.response
    from email.message import Message
    from directive_queue_mcp import mailbox_client
    seen = []

    def urlopen(req, timeout):
        seen.append(req.full_url)
        return urllib.response.addinfourl(io.BytesIO(b'{"count": 2}'), Message(),
                                          req.full_url, code=200)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(mailbox_client, "hub_opener",
                        lambda *a: pytest.fail("proxy opener built"))
    st = s(tmp_path)
    st.memory = {"port": 8007}
    st.memory_sse = "http://100.1.2.3:8007/sse"
    msgs = doctor.memory_checks(st)
    assert msgs == [(True, "memory service http://100.1.2.3:8007: answers (2 memories)")]
    assert seen == ["http://100.1.2.3:8007/api/health"]


def test_peer_status_rows_name_the_proxy_that_carried_the_probe(tmp_path, monkeypatch):
    """With [mailbox] proxy set, peer_status_checks hands it to
    collective.peer_statuses and the rows say so: success is 'answers via proxy
    <p>', a failure keeps its structured error word and adds '(via proxy <p>)';
    a loopback peer's row never mentions it."""
    monkeypatch.setenv("AGENTFLOW_MAILBOX_PROXY", "http://localhost:1056")
    from agentflow_loop import collective
    st = s(tmp_path)
    st.collective = {"peers": [{"install": "tower-b"},
                             {"install": "laptop-b"},
                             {"install": "loop-peer"}]}
    seen = []
    entries = [{"install": "tower-b", "doc": None, "error": "fastpath_timeout",
                "detail": collective.PEER_ERROR_HINTS["fastpath_timeout"],
                "url": "http://100.64.10.2:8788", "tried": ["fastpath"],
                "last_seen": None, "fetched_at": "x"},
               {"install": "laptop-b", "doc": {"updated_at": "x"}, "error": "",
                "detail": "", "url": "http://100.64.1.2:8788", "tried": ["fastpath"],
                "last_seen": "x", "fetched_at": "x"},
               {"install": "loop-peer", "doc": {"updated_at": "x"}, "error": "",
                "detail": "", "url": "http://127.0.0.1:8788", "tried": ["fastpath"],
                "last_seen": "x", "fetched_at": "x"}]

    def statuses(st_, now=None, **kw):
        seen.append(kw.get("proxy"))
        return entries

    monkeypatch.setattr(collective, "peer_statuses", statuses)
    rows = doctor.peer_status_checks(st)
    assert seen == ["http://localhost:1056"]
    assert (False, "fastpath: peer tower-b fastpath_timeout - "
                   + collective.PEER_ERROR_HINTS["fastpath_timeout"]
                   + " (via proxy http://localhost:1056)") in rows
    assert (True, "fastpath: peer laptop-b answers via proxy "
                  "http://localhost:1056") in rows
    assert (True, "fastpath: peer loop-peer answers") in rows


def test_checks_passes_the_resolved_proxy_to_the_fastpath_checks(tmp_path, monkeypatch):
    """checks() resolves [mailbox] proxy and hands it to the real
    collective_serve.fastpath_checks; an injected fastpath_checks seam keeps its
    plain (settings) signature and the param never reaches it."""
    monkeypatch.setenv("AGENTFLOW_MAILBOX_PROXY", "http://localhost:1056")
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    seen = []
    from agentflow_loop import collective_serve
    monkeypatch.setattr(collective_serve, "fastpath_checks",
                        lambda st_, **kw_: seen.append(kw_.get("proxy")) or [])
    doctor.checks(st, mcp_registration=lambda: registration(st),
                  statusline_settings_path=healthy_statusline(tmp_path, st))
    assert seen == ["http://localhost:1056"]


# --- commit signing probe (Commit_Signing_Health_Directive) ---------------------
# The subprocess is faked through the `run` seam: (repo, *args) -> (code, out).
# No test here needs a real signing key.


def _signing_run(cfg, commit_result=(0, "")):
    """A faked subprocess seam: `config --get` answers from cfg; `init` and the
    probe `commit` answer commit_result. Returns (seam, calls)."""
    calls = []

    def run(repo, *args):
        calls.append((repo, args))
        if args[:2] == ("config", "--get"):
            value = cfg.get(args[2], "")
            return (0, value) if value else (1, "")
        if "commit" in args:
            return commit_result
        return 0, ""                                       # init

    return run, calls


def test_commit_signing_reports_off_when_gpgsign_is_not_set(tmp_path):
    for cfg in ({}, {"commit.gpgsign": "false"}):
        run, calls = _signing_run(cfg)
        ok, msg = commit_signing_check(tmp_path, run=run)
        assert ok and msg.startswith("commit signing: off"), cfg
        assert not any("init" in a or "commit" in a for _, a in calls)


def test_commit_signing_probes_a_signed_commit_in_a_throwaway_repo(tmp_path):
    cfg = {"commit.gpgsign": "true", "user.signingkey": "KEY1",
           "gpg.format": "openpgp", "gpg.program": "code-sign-helper"}
    run, calls = _signing_run(cfg)
    ok, msg = commit_signing_check(tmp_path, run=run)
    assert ok and msg == "commit signing: ok"
    probe_repo, probe = next((repo, a) for repo, a in calls if "commit" in a)
    assert probe_repo != tmp_path                  # a temp repo, never the real checkout
    assert "--allow-empty" in probe and "commit.gpgsign=true" in probe
    # this install's real signing config rides through -c flags
    for kv in ("user.signingkey=KEY1", "gpg.format=openpgp",
               "gpg.program=code-sign-helper"):
        assert kv in probe


def test_commit_signing_fail_names_the_helpers_first_error_line(tmp_path):
    run, _ = _signing_run(
        {"commit.gpgsign": "true"},
        commit_result=(128, "error: gpg failed to sign the data\n"
                            "gpg: signing failed: too many open files\n"
                            "fatal: failed to write commit object"))
    ok, msg = commit_signing_check(tmp_path, run=run)
    assert not ok
    assert msg == "commit signing: fail - gpg: signing failed: too many open files"
    assert doctor.severity(ok, msg) == "warn"      # warn-level: never blocks the loop


def test_commit_signing_fail_falls_back_to_the_first_output_line(tmp_path):
    run, _ = _signing_run({"commit.gpgsign": "true"},
                          commit_result=(1, "helper: exploded"))
    ok, msg = commit_signing_check(tmp_path, run=run)
    assert not ok and msg == "commit signing: fail - helper: exploded"
    assert doctor._classify(msg, 1)[0] == "commit_signing.probe"


# --- the level hard-stop row + pulse-mode peer backoff (Pulse_Level_Hard_Stop) -


def test_two_hard_stops_of_one_level_is_a_doctor_row(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    st.state_dir.mkdir(parents=True, exist_ok=True)
    (st.state_dir / "levels.json").write_text(json.dumps(
        {"hard_stops": {"flow": {"streak": 2, "step": "watch",
                                 "at": "2026-10-08T16:00:00"}}}), encoding="utf-8")
    msgs = [m for _, m in doctor.checks(
        st, mcp_registration=lambda: registration(st),
        statusline_settings_path=healthy_statusline(tmp_path, st))]
    row = [m for m in msgs if "hard-stopped" in m]
    assert row == ["level flow hard-stopped twice at step watch"]
    assert doctor.severity(False, row[0]) == "warn"      # a hang is a warn, not a fail


def test_pulse_doctor_runs_the_peer_checks_in_pulse_mode(tmp_path, monkeypatch):
    """checks.doctor_findings passes pulse=True through checks(); the collective
    peer checks then honor peer_health.json. A hand-run doctor passes False."""
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    seen = []
    monkeypatch.setattr(doctor, "peer_status_checks",
                        lambda st_, now=None, pulse=False: seen.append(pulse) or [])
    kw = dict(mcp_registration=lambda: registration(st),
              statusline_settings_path=healthy_statusline(tmp_path, st))
    doctor.checks(st, pulse=True, **kw)
    doctor.checks(st, **kw)
    assert seen == [True, False]


def test_pulse_doctor_runs_the_fastpath_checks_in_pulse_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    seen = []
    from agentflow_loop import collective_serve
    monkeypatch.setattr(collective_serve, "fastpath_checks",
                        lambda st_, **kw_: seen.append(kw_.get("pulse")) or [])
    doctor.checks(st, mcp_registration=lambda: registration(st), pulse=True,
                  statusline_settings_path=healthy_statusline(tmp_path, st))
    assert seen == [True]


def test_a_backed_off_peer_is_reported_not_probed(tmp_path):
    """peer <name> unreachable since <iso> (next probe <iso>): inside the
    window the pulse's peer rows report the standing outage - no probe is
    paid for this beat."""
    from agentflow_loop import peer_health
    st = s(tmp_path)
    st.state_dir.mkdir(parents=True, exist_ok=True)
    st.collective = {"peers": [{"install": "tower-b",
                               "fastpath_url": "http://100.1.2.3:8788"}]}
    t0 = datetime(2026, 10, 8, 16, 0)
    peer_health.PeerHealth(st).record("http://100.1.2.3:8788", False, t0)
    rows = doctor.peer_status_checks(st, now=t0 + timedelta(seconds=60),
                                     pulse=True)
    assert rows == [(False, "fastpath: peer tower-b unreachable since "
                            f"{t0.isoformat(timespec='seconds')} (next probe "
                            f"{(t0 + timedelta(seconds=600)).isoformat(timespec='seconds')})")]


def test_the_backed_off_peer_row_is_once_per_window_not_per_beat(tmp_path):
    """The "unreachable since" row is a once-per-window finding: the first
    backed-off beat emits it, the rest of the window's beats emit nothing for
    that peer, and a re-probe that fails again re-arms it for the new window."""
    from agentflow_loop import peer_health
    st = s(tmp_path)
    st.state_dir.mkdir(parents=True, exist_ok=True)
    st.collective = {"peers": [{"install": "tower-b",
                               "fastpath_url": "http://100.1.2.3:8788"}]}
    url = "http://100.1.2.3:8788"
    t0 = datetime(2026, 10, 8, 16, 0)
    health = peer_health.PeerHealth(st)
    health.record(url, False, t0)
    rows = doctor.peer_status_checks(st, now=t0 + timedelta(seconds=60),
                                     pulse=True)
    assert [m for _, m in rows] == \
        ["fastpath: peer tower-b unreachable since "
         f"{t0.isoformat(timespec='seconds')} (next probe "
         f"{(t0 + timedelta(seconds=600)).isoformat(timespec='seconds')})"]
    # the rest of the window's beats emit no row for this peer
    for seconds in (120, 300, 599):
        assert doctor.peer_status_checks(
            st, now=t0 + timedelta(seconds=seconds), pulse=True) == []
    # the window expires, the re-probe fails again: a new window re-arms the row
    # (record() is what the probe path writes on that failure - failures=2 now,
    # so the doubled window's next probe is t0 + 600 + 1200)
    health.record(url, False, t0 + timedelta(seconds=600))
    rows = doctor.peer_status_checks(st, now=t0 + timedelta(seconds=660),
                                     pulse=True)
    assert [m for _, m in rows] == \
        ["fastpath: peer tower-b unreachable since "
         f"{t0.isoformat(timespec='seconds')} (next probe "
         f"{(t0 + timedelta(seconds=1800)).isoformat(timespec='seconds')})"]


def test_the_hand_run_peer_rows_probe_for_real(tmp_path, monkeypatch):
    """pulse=False never consults peer_health.json: a hand-run doctor reaches
    every peer even inside the pulse's backoff window."""
    st = s(tmp_path)
    st.collective = {"peers": [{"install": "tower-b"}]}
    seen = []
    from agentflow_loop import collective
    monkeypatch.setattr(collective, "peer_statuses",
                        lambda st_, now=None, pulse=False, **kw:
                        seen.append(pulse) or [])
    doctor.peer_status_checks(st, pulse=False)
    doctor.peer_status_checks(st, pulse=True)
    assert seen == [False, True]
# --- the resource-kill check (Agent_Resource_Tracking item 5) -------------------
#
# resource-runs.jsonl lines with exit="resource-kill-suspected" in the last 24h
# are the machine reporting a dispatch that died with no exit code - the check
# counts them and names the kinds.


def _kill_line(pid, at, kind="devin"):
    return {"at": at.isoformat(), "agent_kind": kind, "repo": "R",
            "file": "d.md", "pid": pid, "peak_mb": 700.0,
            "exit": "resource-kill-suspected"}


def test_resource_kill_check_is_quiet_without_a_ledger(tmp_path):
    ok, msg = doctor.resource_kill_check(s(tmp_path))
    assert ok and msg == "resource kills: none suspected in 24h"


def test_resource_kill_check_counts_fresh_suspects_and_names_kinds(tmp_path):
    st = s(tmp_path)
    st.state_dir.mkdir(parents=True)
    now = datetime.now()
    lines = [_kill_line(1, now - timedelta(hours=1)),
             _kill_line(2, now - timedelta(hours=2), kind="claude"),
             _kill_line(3, now - timedelta(hours=30)),           # stale: not counted
             {"at": (now - timedelta(hours=1)).isoformat(), "agent_kind": "devin",
              "repo": "R", "file": "d.md", "pid": 4, "peak_mb": 5, "exit": 0}]
    (st.state_dir / "resource-runs.jsonl").write_text(
        "".join(json.dumps(l) + "\n" for l in lines), encoding="utf-8")
    ok, msg = doctor.resource_kill_check(st, now=now)
    assert not ok and msg == "resource kills: 2 suspected in 24h (claude, devin)"


def test_resource_kill_rows_classify_as_a_warn_with_the_retune_hint():
    check_id, severity, hint = doctor._classify(
        "resource kills: 2 suspected in 24h (claude, devin)", 1)
    assert (check_id, severity) == ("resources.kills", "warn")
    assert "agent_ram_gb" in hint


def test_checks_reports_the_resource_kill_row(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path)
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    rows = [(ok, m) for ok, m in results if m.startswith("resource kills:")]
    assert len(rows) == 1 and rows[0][0] is True


def test_checks_reports_the_rebalance_row(tmp_path, monkeypatch):
    """[rebalance] enabled: doctor's row counts what a pass would move (the
    dry-run preview the directive names); off reports off, never a probe."""
    from agentflow_loop import deps as deps_mod, row_rebalancer
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    st = s(tmp_path, name="personal-laptop")      # the stale target is a peer, not this install
    st.rebalance = {"enabled": True, "dry_run": True}
    st.collective = {}
    peer = {"install": "tower-b",
            "doc": {"updated_at": (datetime.now() - timedelta(hours=10)).isoformat(),
                    "capacity": {"agents_max": 2, "agents_running": 0}}}
    row = SimpleNamespace(
        repo="DemoRepo", file="Row_Directive.md", queue_label="Approved",
        assigned_to="devin-tower", needs="",
        queue_log=("2026-10-15 19:00 · robert-claude-laptop · Queued → Approved — "
                   "dispatch deferred to tower-b",))
    monkeypatch.setattr(deps_mod, "default",
                        lambda settings, ledger:
                        SimpleNamespace(directives=lambda: [row]))
    monkeypatch.setattr(row_rebalancer.peers, "cached",
                        lambda settings, now_, **kw: [peer])
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    rows = [(ok, m) for ok, m in results if m.startswith("rebalance:")]
    assert rows == [(True, "rebalance: 1 rows would move")]


# --- the kernel-pool check (Auto_Reclaim_Before_Heavy_Start) ------------------
#
# Paged+nonpaged kernel memory past kernel_pool_warn_gb is a driver-level leak
# only a reboot reclaims; the doctor reports it, never acts.


def test_kernel_pool_check_warns_above_the_threshold(tmp_path):
    st = s(tmp_path)
    st.harness = {"kernel_pool_warn_gb": 3.0}
    ok, msg = doctor.kernel_pool_check(st, probe=lambda: 7.3)
    assert not ok and msg == "kernel pool: 7.3 GB - only a reboot reclaims it"


def test_kernel_pool_check_passes_at_the_threshold_and_when_unreadable(tmp_path):
    st = s(tmp_path)
    st.harness = {"kernel_pool_warn_gb": 3.0}
    assert doctor.kernel_pool_check(st, probe=lambda: 3.0) == \
        (True, "kernel pool: 3.0 GB")
    assert doctor.kernel_pool_check(st, probe=lambda: None) == \
        (True, "kernel pool: unreadable")


# --- the dispatch live-run / phantom rows (Dispatch_Rollback_Live_Run) --------
#
# Report-only: a live dispatcher-launched run parked on a non-In-progress row
# is the rollback-stranded shape smart-kill tier C holds, and an In progress
# row with no run and no marker is the phantom the sweep owns.


def _directive(tmp_path, name="Demo.md", status="Approved", log=()):
    """A directive file with a real queue block store.read_state parses,
    plus the scan-row namespace phantom_dispatch_checks consumes."""
    from directive_queue_mcp import queue_block as qb
    ws = tmp_path / "ws" / "DemoRepo"
    path = ws / "docs" / "directives" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Demo\n\n" + qb.render(qb.QueueState(
        status, "devin", log=tuple(log))) + "\n", encoding="utf-8")
    return SimpleNamespace(repo="DemoRepo", path=path, status=status,
                           has_queue_block=True)


def _live_run_rows(rows):
    return [r for r in rows if r[1].startswith("dispatch live-run:")]


def test_live_run_under_non_in_progress_row_is_flagged(tmp_path):
    d = _directive(tmp_path, status="Approved")
    runs = {("demorepo", "demo.md"):
            {"pid": 4242, "started": "2026-10-26T15:13:00"}}
    rows = doctor.phantom_dispatch_checks(
        s(tmp_path), scan=lambda ws: [d], runs=runs,
        alive=lambda rec: True, now=datetime(2026, 10, 26, 15, 30))
    assert rows[0] == (True, "dispatch phantoms: none")
    live = _live_run_rows(rows)
    assert live and not live[0][0]
    assert "demorepo/demo.md" in live[0][1] and "4242" in live[0][1] \
        and "17m" in live[0][1]


def test_launched_line_after_rollback_without_in_progress_is_flagged(tmp_path):
    """The second shape: no run record, but the status log's own word says a
    launch followed the rollback with no -> In progress write between."""
    log = ("2026-10-26 15:08 · dispatcher · In progress → Approved — "
           "dispatch rolled back: stale dispatch marker (stage provision)",
           "2026-10-26 15:13 · dispatcher · launched pid=4242; worktree C:/wt")
    d = _directive(tmp_path, status="Approved", log=log)
    rows = doctor.phantom_dispatch_checks(
        s(tmp_path), scan=lambda ws: [d], runs={},
        alive=lambda rec: False, now=datetime(2026, 10, 26, 15, 30))
    live = _live_run_rows(rows)
    assert live and not live[0][0]
    assert "pid 4242" in live[0][1] and "17m" in live[0][1]


def test_launched_line_after_a_reclaimed_rollback_is_not_flagged(tmp_path):
    """A re-claim's -> In progress write between the rollback and the launch
    line makes the sequence healthy again - nothing to report."""
    log = ("2026-10-26 15:08 · dispatcher · In progress → Approved — "
           "dispatch rolled back: stale dispatch marker (stage provision)",
           "2026-10-26 15:09 · dispatcher · Approved → In progress — "
           "dispatch re-claimed after rollback; launched pid=4242",
           "2026-10-26 15:13 · dispatcher · launched pid=4242; worktree C:/wt")
    assert doctor._stranded_launch(log) is None


def test_no_live_run_findings_on_a_clean_install(tmp_path):
    d = _directive(tmp_path, status="Approved")
    rows = doctor.phantom_dispatch_checks(
        s(tmp_path), scan=lambda ws: [d], runs={}, alive=lambda rec: False)
    assert (True, "dispatch phantoms: none") in rows
    assert (True, "dispatch live-run: none") in rows


def test_terminal_rows_are_not_live_run_findings(tmp_path):
    """A live run under Done/Review/Blocked is tier-A business, not this
    check's - the live-run row only names non-terminal, non-In-progress
    statuses."""
    d = _directive(tmp_path, status="Blocked")
    runs = {("demorepo", "demo.md"): {"pid": 4242}}
    rows = doctor.phantom_dispatch_checks(
        s(tmp_path), scan=lambda ws: [d], runs=runs, alive=lambda rec: True)
    assert (True, "dispatch live-run: none") in rows


def test_doctor_lint_row_says_partial_when_the_budget_runs_out(tmp_path, monkeypatch):
    """A spent lint budget is visible on the doctor row, never silent: the row
    names the deferred count and the rest of the digest still follows."""
    from agentflow_loop import directive_lint_sweep
    monkeypatch.setattr(doctor.accounts, "check_all", GREEN)
    monkeypatch.setattr(directive_lint_sweep, "DOCTOR_BUDGET_S", 0.0)
    st = s(tmp_path)
    repo = st.workspace / "SomeRepo"
    (repo / "docs" / "directives").mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / "docs" / "directives" / "Some_Directive.md").write_text(
        "# Some\n\n<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
        "| Status | Draft |\n<!-- queue:end -->\n", encoding="utf-8")
    results = doctor.checks(st, mcp_registration=lambda: registration(st),
                            statusline_settings_path=healthy_statusline(tmp_path, st))
    hits = [m for ok, m in results if m.startswith("directive lint:")]
    assert hits == ["directive lint: partial (budget 0s, 1 of 1 row(s) not re-linted "
                    "this pass); clean"]
