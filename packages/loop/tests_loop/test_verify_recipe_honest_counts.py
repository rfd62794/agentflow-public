"""honest_counts: Windows-only skips (the platform_skips contract) do not break the 0-skip floor off Windows."""

import os
import subprocess
import sys

import pytest

from agentflow_loop.verify_recipe import counts_of, honest_counts, skip_floor_reason

HEAD = "=========================== short test summary info ============================\n"
END = "================== 10 passed, 4 skipped in 1.23s ==================\n"
OUT = (
    HEAD +
    "SKIPPED [2] packages/a/test_x.py:10: windows-only: the venv shim is a Windows shape\n"
    "SKIPPED [1] packages/b/test_y.py:5: windows-only: needs Windows PowerShell\n"
    "SKIPPED [1] packages/c/test_z.py:7: no C compiler for the Windows CLI shim\n"
    + END
)
COUNTS = {"passed": 10, "failed": 0, "skipped": 4, "error": 0}


def test_off_windows_only_the_windows_only_skips_are_taken_out():
    got = honest_counts(OUT, COUNTS, windows=False)
    assert got["skipped"] == 1                      # the unexplained skip still counts
    assert got["passed"] == 10 and COUNTS["skipped"] == 4   # input is not mutated


def test_on_windows_nothing_changes():
    assert honest_counts(OUT, COUNTS, windows=True) == COUNTS


def test_without_rs_lines_or_skips_nothing_changes():
    assert honest_counts("", COUNTS, windows=False) == COUNTS
    none = {"passed": 3, "failed": 0, "skipped": 0, "error": 0}
    assert honest_counts(OUT, none, windows=False) == none
    assert honest_counts(OUT, {}, windows=False) == {}


def test_only_windows_only_reasons_count_not_lookalikes():
    out = HEAD + "SKIPPED [3] t.py:1: not windows-only: just a plain skip\n" + END
    assert honest_counts(out, {"skipped": 3}, windows=False) == {"skipped": 3}


def test_more_excused_lines_than_counted_skips_excuses_none():
    out = HEAD + "SKIPPED [9] t.py:1: windows-only: x\n" + END
    assert honest_counts(out, {"skipped": 2}, windows=False) == {"skipped": 2}


@pytest.mark.parametrize("verbosity", [[], ["-q"]])
def test_a_line_a_test_prints_outside_the_summary_excuses_nothing(tmp_path, verbosity):
    """Real pytest output: one windows-only skip, one plain skip, and a test that prints a
    look-alike line at exit, where capture no longer holds it."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "test_x.py").write_text(
        "import atexit, pytest\n"
        "@pytest.mark.skip(reason='windows-only: real')\n"
        "def test_a(): pass\n"
        "@pytest.mark.skip(reason='unexplained')\n"
        "def test_b(): pass\n"
        "def test_c():\n"
        "    atexit.register(print, 'SKIPPED [1] t.py:1: windows-only: forged')\n")
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", NO_COLOR="1")
    env.pop("FORCE_COLOR", None)
    out = subprocess.run([sys.executable, "-m", "pytest", "-rs", "-p", "no:cacheprovider",
                          *verbosity], cwd=tmp_path, env=env, capture_output=True,
                         text=True, check=False).stdout
    assert "windows-only: forged" in out
    assert honest_counts(out, counts_of(out), windows=False)["skipped"] == 1


# ---- skip_floor_reason: the floor verdict names the skips that count ----------------

def test_the_floor_reason_names_each_counted_skip_and_never_a_windows_only_one():
    assert skip_floor_reason(OUT, 1) == (
        "1 skipped (the floor is 0 skipped): "
        "packages/c/test_z.py:7: no C compiler for the Windows CLI shim")


def test_a_folded_skip_carries_its_count_and_a_long_list_is_capped():
    rows = "".join(f"SKIPPED [{n}] t{n}.py:1: reason {n}\n" for n in (1, 2, 1, 1, 1))
    got = skip_floor_reason(HEAD + rows + END, 6)
    assert got == ("6 skipped (the floor is 0 skipped): t1.py:1: reason 1; "
                   "t2.py:1: reason 2 [2]; t1.py:1: reason 1; +2 more")


def test_all_windows_only_or_no_summary_keeps_the_bare_reason_byte_for_byte():
    # verify_cloud_evidence.accept matches the bare text exactly on that path.
    only_win = HEAD + "SKIPPED [2] a.py:1: windows-only: x\n" + END
    assert skip_floor_reason(only_win, 2) == "2 skipped (the floor is 0 skipped)"
    assert skip_floor_reason("", 3) == "3 skipped (the floor is 0 skipped)"
    stray = "SKIPPED [1] t.py:1: printed outside any summary\n" + END
    assert skip_floor_reason(stray, 1) == "1 skipped (the floor is 0 skipped)"
