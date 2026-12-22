"""Regression guard: no `packages/` source calls bare `devin list`/`devin ls`.

The bare subcommand opens an interactive picker and hangs a headless run -
the 2026-09-25 incident behind Small_Fixes_3 item 7 came from an ad-hoc
probe, not committed code, but this test keeps it that way. Narrow on
purpose: the literal `"devin", "list"` / `devin_cli, "list"` command-list
shape, a devin token immediately followed by a quoted list/ls word.
`devin models list` (a different, safe subcommand) and `git worktree list`
must not flag; a matching line carrying `--format json` is the safe form
(`devin list --format json`, as runner.devin_sessions already calls it).
"""

import re
from pathlib import Path

PACKAGES = Path(__file__).resolve().parents[2]

_BARE_LIST = re.compile(r"\bdevin[\w]*[\"']?\s*,\s*[\"'](?:list|ls)[\"']")
_JSON_FORMAT = re.compile(r"--format[\"'\s,]+json")


def _sources():
    for path in sorted(PACKAGES.rglob("*.py")):
        if any(part.startswith("tests_") for part in path.parts):
            continue
        if path.name == Path(__file__).name:
            continue
        yield path


def _bad_lines(path):
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return
    for n, line in enumerate(lines, 1):
        if _BARE_LIST.search(line) and not _JSON_FORMAT.search(line):
            try:
                rel = path.relative_to(PACKAGES)
            except ValueError:                   # probe files outside packages/
                rel = path
            yield f"{rel}:{n}: {line.strip()}"


def test_no_bare_devin_list_calls():
    offenders = [line for path in _sources() for line in _bad_lines(path)]
    assert offenders == []


def test_the_guard_catches_a_bare_list_call(tmp_path):
    fake = tmp_path / "offender.py"
    fake.write_text('subprocess.run(["devin", "list"])\n', encoding="utf-8")
    assert list(_bad_lines(fake))                          # bare list: caught
    fake.write_text('subprocess.run(["devin", "ls"])\n', encoding="utf-8")
    assert list(_bad_lines(fake))                          # bare ls: caught
    fake.write_text('subprocess.run(["devin", "list", "--format", "json"])\n',
                    encoding="utf-8")
    assert list(_bad_lines(fake)) == []                    # json format: fine
    fake.write_text('subprocess.run(["devin", "--format", "json", "list"])\n',
                    encoding="utf-8")
    assert list(_bad_lines(fake)) == []
    fake.write_text('subprocess.run([devin_cli, "models", "list"])\n',
                    encoding="utf-8")
    assert list(_bad_lines(fake)) == []                    # models list: not this picker
    fake.write_text('subprocess.run(["git", "worktree", "list", "--porcelain"])\n',
                    encoding="utf-8")
    assert list(_bad_lines(fake)) == []                    # git's list: unrelated
