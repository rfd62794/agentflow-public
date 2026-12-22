"""Regression guard: a file that launches a nested pytest strips PYTEST_ADDOPTS.

Under `agentflow verify` the suite's PYTEST_ADDOPTS carries
`--basetemp=<the suite's live basetemp>`. A nested `python -m pytest` that
inherits it rm -rf's that basetemp - every Linux verify went NOT SAFE when
test_windows_only_mark's sync test did exactly that (tmp dirs of running
tests vanished, and the nested run hit its 60s timeout doing the wipe).
`-o addopts=...` does not help: it overrides the ini value, never the env.

Narrow on purpose: any packages/ file holding the `"-m", "pytest"` argv shape
must also name PYTEST_ADDOPTS (stripping it, or pinning its own value).
ALLOWED lists the files whose shape launches nothing that inherits it.
"""

import re
from pathlib import Path

PACKAGES = Path(__file__).resolve().parents[2]

_LAUNCH = re.compile(r"[\"']-m[\"']\s*,\s*[\"']pytest[\"']")

ALLOWED = {
    # process-table fixture strings for the idle check; nothing is launched
    "loop/tests_loop/test_vm_idle_shutdown.py",
    # pytest_cmd handed to staged_runner, whose _child_env strips PYTEST_ADDOPTS
    "loop/tests_loop/test_staged_runner.py",
}


def _sources():
    for path in sorted(PACKAGES.rglob("*.py")):
        if ".venv" in path.parts or path.name == Path(__file__).name:
            continue
        yield path


def _offends(path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return bool(_LAUNCH.search(text)) and "PYTEST_ADDOPTS" not in text


def test_every_nested_pytest_launch_strips_the_callers_addopts():
    offenders = [path.relative_to(PACKAGES).as_posix() for path in _sources()
                 if _offends(path)]
    assert [p for p in offenders if p not in ALLOWED] == []


def test_the_allowlist_has_no_stale_entries():
    # an entry that no longer matches the launch shape is dead weight
    for rel in ALLOWED:
        path = PACKAGES / rel
        assert path.exists(), rel
        assert _LAUNCH.search(path.read_text(encoding="utf-8")), rel


def test_the_guard_catches_an_inheriting_launch(tmp_path):
    fake = tmp_path / "offender.py"
    fake.write_text('subprocess.run([sys.executable, "-m", "pytest", "-q"])\n',
                    encoding="utf-8")
    assert _offends(fake)                                   # inherits: caught
    fake.write_text('env = {k: v for k, v in os.environ.items()\n'
                    '       if k != "PYTEST_ADDOPTS"}\n'
                    'subprocess.run([sys.executable, "-m", "pytest"], env=env)\n',
                    encoding="utf-8")
    assert not _offends(fake)                               # stripped: fine
    fake.write_text("subprocess.run(['python', '-m', 'pytest'])\n", encoding="utf-8")
    assert _offends(fake)                                   # single quotes: caught
