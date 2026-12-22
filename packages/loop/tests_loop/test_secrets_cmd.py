"""`agentflow secrets set|check` (Secrets_Set_Command_Directive): the secrets-file
line edit, backup+ACL dance and audit line - all fakes: reader/run/out injected,
tmp_path files, never a real icacls, prompt or live secrets file. The sentinel
value must never appear in any captured output."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

from agentflow_loop import secrets_cmd

SENTINEL = "sk-test-9f8e7d6c5b4a3b2c1d"


def settings(tmp_path, **kw):
    base = dict(secrets_file=tmp_path / "secrets.env", state_dir=tmp_path / "state")
    base.update(kw)
    return SimpleNamespace(**base)


def ok_run(calls):
    return lambda argv: calls.append(list(argv)) or SimpleNamespace(
        returncode=0, stdout="", stderr="")


def out_lines():
    lines = []
    return lines, lambda m: lines.append(str(m))


def test_set_replaces_only_named_line_and_preserves_others(tmp_path):
    f = tmp_path / "secrets.env"
    f.write_bytes(b"# comment\r\nFOO=keep\r\nGEMINI_API_KEY=old\r\n"
                  b"export GEMINI_API_KEY=leave\r\nBLANK\r\n")
    lines, out = out_lines()
    rc = secrets_cmd.set_secret(settings(tmp_path), "GEMINI_API_KEY",
                                reader=lambda: SENTINEL, run=ok_run([]), out=out)
    assert rc == 0
    raw = f.read_bytes()
    assert f"GEMINI_API_KEY={SENTINEL}\r\n".encode() in raw
    assert b"export GEMINI_API_KEY=leave\r\n" in raw      # export lines untouched
    for intact in (b"# comment\r\n", b"FOO=keep\r\n", b"BLANK\r\n"):
        assert intact in raw                             # byte-for-byte
    assert raw.count(b"GEMINI_API_KEY=") == 2            # only the plain line replaced


def test_value_never_leaks_into_any_output(tmp_path, capsys):
    f = tmp_path / "secrets.env"
    lines, out = out_lines()
    secrets_cmd.set_secret(settings(tmp_path), "GEMINI_API_KEY",
                           reader=lambda: SENTINEL, run=ok_run([]), out=out)
    secrets_cmd.check_secret(settings(tmp_path), "GEMINI_API_KEY", env={}, out=out)
    secrets_cmd.set_secret(settings(tmp_path), "lower name", out=out)
    secrets_cmd.set_secret(settings(tmp_path), "GEMINI_API_KEY",
                           reader=lambda: "", run=ok_run([]), out=out)
    audit = (tmp_path / "state" / "secrets-audit.jsonl").read_text()
    blob = "\n".join(lines) + capsys.readouterr().out + audit
    assert SENTINEL not in blob
    assert all(b"sentinel" not in p.name.encode() for p in tmp_path.glob("*.bak-*"))


def test_value_comes_from_prompt_or_stdin_only(tmp_path, monkeypatch):
    """TTY -> getpass; pipe -> one stdin line; never argv or an env var."""
    import io
    called = []
    monkeypatch.setattr(secrets_cmd.sys, "stdin",
                        SimpleNamespace(isatty=lambda: True))
    secrets_cmd._read_value(getpass_fn=lambda prompt="": called.append(prompt)
                            or SENTINEL)
    assert called
    monkeypatch.setattr(secrets_cmd.sys, "stdin",
                        io.StringIO(SENTINEL + "\nsecond line\n"))
    assert secrets_cmd._read_value() == SENTINEL       # exactly one line
    # an env var named like the key is never a source - stdin still wins
    monkeypatch.setenv("GEMINI_API_KEY", "env-value")
    monkeypatch.setattr(secrets_cmd.sys, "stdin", io.StringIO("stdin-value\n"))
    assert secrets_cmd._read_value() == "stdin-value"


def test_bad_name_refused(tmp_path):
    lines, out = out_lines()
    for bad in ("lower", "1ABC", "A-B", "NAME HERE", "N;rm"):
        assert secrets_cmd.set_secret(settings(tmp_path), bad,
                                      reader=lambda: SENTINEL, run=ok_run([]), out=out) == 1
    assert not (tmp_path / "secrets.env").exists()       # refused before file access
    assert all("not a valid NAME" in m for m in lines)


def test_backup_made_and_pruned(tmp_path):
    f = tmp_path / "secrets.env"
    f.write_text("A=1\n", encoding="utf-8")
    st = settings(tmp_path)
    now = datetime(2026, 10, 4, 12, 0, 0, tzinfo=timezone.utc)
    lines, out = out_lines()
    secrets_cmd.set_secret(st, "A", reader=lambda: SENTINEL, out=out, now=now)
    backup = tmp_path / "secrets.env.bak-20261004-120000"
    assert backup.read_text() == "A=1\n"                 # prior content preserved
    # six more sets: only the newest five backups survive
    for i in range(1, 7):
        now_i = datetime(2026, 10, 4, 12, 0, i, tzinfo=timezone.utc)
        secrets_cmd.set_secret(st, "A", reader=lambda: SENTINEL, run=ok_run([]), out=out, now=now_i)
    names = sorted(p.name for p in tmp_path.glob("secrets.env.bak-*"))
    assert len(names) == 5
    assert "secrets.env.bak-20261004-120000" not in names


def test_acl_reapplied_after_replace(tmp_path):
    f = tmp_path / "secrets.env"
    f.write_text("A=1\n", encoding="utf-8")
    calls = []
    rc = secrets_cmd.set_secret(settings(tmp_path), "A",
                                reader=lambda: SENTINEL,
                                run=ok_run(calls), out=lambda m: None,
                                user="robert")
    assert rc == 0
    import os
    if os.name == "nt":
        flat = [" ".join(c) for c in calls]
        assert any("/save" in c for c in flat)
        assert any("/restore" in c for c in flat)
    # restore failure -> error line, backup kept, exit 1
    calls2, lines2 = [], []
    f2 = tmp_path / "s2.env"
    f2.write_text("B=1\n", encoding="utf-8")
    st2 = settings(tmp_path)
    st2.secrets_file = f2
    now2 = datetime(2026, 10, 4, 13, 0, 0, tzinfo=timezone.utc)

    def bad_run(argv):
        calls2.append(list(argv))
        return SimpleNamespace(returncode=1 if "/restore" in argv else 0)

    rc2 = secrets_cmd.set_secret(st2, "B", reader=lambda: SENTINEL, run=bad_run,
                                 out=lines2.append, now=now2)
    if os.name == "nt":
        assert rc2 == 1
        assert any("ACL restore failed" in m for m in lines2)
        assert (tmp_path / "s2.env.bak-20261004-130000").exists()


def test_check_reports_presence_and_length_only(tmp_path):
    f = tmp_path / "secrets.env"
    f.write_text(f"GEMINI_API_KEY={SENTINEL}\nOTHER=x\n", encoding="utf-8")
    st = settings(tmp_path)
    lines, out = out_lines()
    secrets_cmd.check_secret(st, "GEMINI_API_KEY", env={}, out=out)
    assert lines[0] == f"GEMINI_API_KEY: present (len {len(SENTINEL)})"
    assert lines[1] == "env: unset"
    lines.clear()
    secrets_cmd.check_secret(st, "NOPE", env={"NOPE": "y"}, out=out)
    assert lines == ["NOPE: absent", "env: set (differs from file)"]
    lines.clear()
    secrets_cmd.check_secret(st, "GEMINI_API_KEY", env={"GEMINI_API_KEY": SENTINEL},
                             out=out)
    assert lines[-1] == "env: set (same as file)"
    assert SENTINEL not in "\n".join(lines)              # presence+length only


def test_audit_line_written_without_value(tmp_path):
    st = settings(tmp_path)
    lines, out = out_lines()
    secrets_cmd.set_secret(st, "A", reader=lambda: SENTINEL, run=ok_run([]), out=out,
                           parent_namer=lambda: "pwsh.exe")
    audit = (tmp_path / "state" / "secrets-audit.jsonl").read_text().splitlines()
    assert len(audit) == 1
    rec = json.loads(audit[0])
    assert rec["action"] == "set" and rec["name"] == "A"
    assert rec["len"] == len(SENTINEL) and rec["parent"] == "pwsh.exe"
    for key in ("ts", "actor", "host", "pid", "ppid", "backup"):
        assert key in rec
    assert SENTINEL not in audit[0]
    # check writes no audit line
    secrets_cmd.check_secret(st, "A", env={}, out=out)
    assert len((tmp_path / "state" / "secrets-audit.jsonl")
               .read_text().splitlines()) == 1


# --- #1597 review: owner-only before bytes, fullmatch, tmp cleanup, /save rc --


def test_bak_and_tmp_are_owner_only_before_any_secret_bytes(tmp_path):
    """The grant/chmod must land while the file is still empty - a tightened
    file written afterwards can never expose the secret under loose perms.
    Windows locks with `icacls /grant:r`, POSIX with chmod 0600: both count."""
    import os
    from pathlib import Path
    f = tmp_path / "secrets.env"
    f.write_bytes(b"GEMINI_API_KEY=old\n")
    seen_at_lockdown, calls = {}, []
    real_write = Path.write_bytes
    real_chmod = os.chmod

    def spy_write(self, data):
        if "secrets" in self.name or self.name.startswith(".secrets"):
            assert str(self) in seen_at_lockdown, f"{self.name} written unlocked"
            assert seen_at_lockdown[str(self)] == b"", f"{self.name} held bytes at lockdown"
        return real_write(self, data)

    def spy_chmod(path, mode, *a, **k):
        if mode == 0o600:
            seen_at_lockdown[str(path)] = Path(path).read_bytes()
        return real_chmod(path, mode, *a, **k)

    def run(argv):
        calls.append(list(argv))
        if "/grant:r" in argv:
            seen_at_lockdown[argv[1]] = Path(argv[1]).read_bytes()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkey = __import__("pytest").MonkeyPatch()
    monkey.setattr(Path, "write_bytes", spy_write)
    monkey.setattr(os, "chmod", spy_chmod)
    try:
        rc = secrets_cmd.set_secret(settings(tmp_path), "GEMINI_API_KEY",
                                    reader=lambda: SENTINEL, run=run,
                                    out=out_lines()[1])
    finally:
        monkey.undo()
    assert rc == 0
    baks = [p.name for p in tmp_path.glob("secrets.env.bak-*")]
    assert len(baks) == 1                                 # backup was locked
    if os.name == "nt":
        assert len([c[1] for c in calls if "/grant:r" in c]) >= 2   # bak + tmp
    else:
        assert len(seen_at_lockdown) >= 2                 # bak + tmp chmodded while empty


def test_name_rejects_newline_and_space_before_any_file_access(tmp_path):
    """`$` in the old regex accepted "FOO\n" - one line-break injected a second
    line into the file. fullmatch closes it; the reader must never run."""
    def reader():
        raise AssertionError("reader ran on a refused name")
    lines, out = out_lines()
    for bad in ("FOO\n", "FOO BAR", "foo", "1FOO"):
        assert secrets_cmd.set_secret(settings(tmp_path), bad, reader=reader,
                                      run=ok_run([]), out=out) == 1
    assert not (tmp_path / "secrets.env").exists()
    assert not list(tmp_path.glob("*.bak-*")) and not list(tmp_path.glob("*.tmp"))


def test_tmp_with_secret_bytes_is_removed_on_write_failure(tmp_path, monkeypatch):
    import os
    f = tmp_path / "secrets.env"
    f.write_bytes(b"GEMINI_API_KEY=old\n")
    monkeypatch.setattr(os, "replace",
                        lambda *a: (_ for _ in ()).throw(OSError("locked")))
    lines, out = out_lines()
    rc = secrets_cmd.set_secret(settings(tmp_path), "GEMINI_API_KEY",
                                reader=lambda: SENTINEL, run=ok_run([]), out=out)
    assert rc == 1
    leftovers = [p for p in tmp_path.iterdir() if ".tmp" in p.name]
    assert leftovers == []                      # partial secret tmp is gone
    blob = "\n".join(lines)
    assert SENTINEL not in blob and "write failed" in blob


def test_failed_acl_save_aborts_and_two_sets_same_second_keep_both(tmp_path):
    from datetime import datetime, timezone
    f = tmp_path / "secrets.env"
    f.write_bytes(b"GEMINI_API_KEY=v0\n")

    def fail_save(argv):
        rc = 1 if "/save" in argv else 0
        return SimpleNamespace(returncode=rc, stdout="", stderr="")
    rc = secrets_cmd.set_secret(settings(tmp_path), "GEMINI_API_KEY",
                                reader=lambda: SENTINEL, run=fail_save,
                                out=out_lines()[1])
    if __import__("os").name == "nt":             # the /save path is Windows
        assert rc == 1
        assert f.read_bytes() == b"GEMINI_API_KEY=v0\n"      # untouched
        assert not list(tmp_path.glob("*.bak-*"))            # no bytes copied
    else:
        # POSIX has no /save step, so that first set succeeded: put the file back to
        # its v0 state so the same-second-collision half below starts identically.
        f.write_bytes(b"GEMINI_API_KEY=v0\n")
        for stale in tmp_path.glob("secrets.env.bak-*"):
            stale.unlink()

    now = datetime(2026, 10, 4, 12, 0, 0, tzinfo=timezone.utc)
    assert secrets_cmd.set_secret(settings(tmp_path), "GEMINI_API_KEY",
                                  reader=lambda: "v1", run=ok_run([]),
                                  out=out_lines()[1], now=now) == 0
    assert secrets_cmd.set_secret(settings(tmp_path), "GEMINI_API_KEY",
                                  reader=lambda: "v2", run=ok_run([]),
                                  out=out_lines()[1], now=now) == 0
    bodies = sorted(p.read_bytes() for p in tmp_path.glob("secrets.env.bak-*"))
    assert len(bodies) == 2                                  # v0 and v1 both kept
    assert b"=v0\n" in bodies[0] + bodies[1]
    assert b"=v1\n" in bodies[0] + bodies[1]
