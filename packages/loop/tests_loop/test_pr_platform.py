"""PR platform flags (Linux safe / Windows safe / both) and the merge-gate hold."""

from types import SimpleNamespace

import pytest
from agentflow_loop import pr_platform as pp


@pytest.mark.parametrize("text,want", [
    ("linux", "linux"), ("Linux safe", "linux"), ("WINDOWS-safe", "windows"),
    ("win32", "windows"), ("both", "both"), ("Linux and Windows", "both"),
    ("linux, windows", "both"), ("either", "both"), ("", None), ("mac", None),
    ("windows.", "windows"), ("windows (Win32 calls)", "windows"), ("`windows`", "windows"),
    ("**windows**", "windows"), ("Linux only, not Windows", "linux"),
    ("windows, never linux", "windows"), ("Linux/Windows", "both"),
])
def test_normalize(text, want):
    assert pp.normalize(text) == want


def test_body_line_is_read_and_the_last_one_wins():
    body = "Before: x\n\nPlatform-safe: linux\n\nnotes\n- **Platform-safe:** windows\n"
    assert pp.from_body(body) == "windows"
    assert pp.from_body("Platform safe: both") == "both"
    assert pp.from_body("no flag here, platform-safe is discussed") is None


def test_labels_alone_and_together():
    assert pp.from_labels([{"name": "platform:linux-safe"}]) == "linux"
    assert pp.from_labels(["platform:windows-safe"]) == "windows"
    assert pp.from_labels(["platform:linux-safe", "platform:windows-safe"]) == "both"
    assert pp.from_labels(["platform:both-safe"]) == "both"
    assert pp.from_labels([{"name": "bug"}]) is None


def test_body_wins_over_labels():
    view = {"body": "Platform-safe: windows", "labels": [{"name": "platform:linux-safe"}]}
    assert pp.flag_of(view) == "windows"
    assert pp.flag_of({"labels": [{"name": "platform:linux-safe"}]}) == "linux"
    assert pp.flag_of(None) is None


def test_suggest_from_paths_and_tokens():
    assert pp.suggest(["install/bootstrap.ps1"])[0] == "windows"
    assert pp.suggest(["infra/gcp/runner.sh"])[0] == "linux"
    assert pp.suggest(["packages/loop/agentflow_loop/x.py"], "+x = 1\n")[0] == "both"
    flag, why = pp.suggest(["a.py"], "+++ b/a.py\n+import winreg\n")
    assert flag == "windows" and "winreg" in why[0]
    flag, _ = pp.suggest(["t.py"], "+@pytest.mark.windows_only(reason='x')\n")
    assert flag == "windows"
    flag, why = pp.suggest(["run.ps1", "infra/a.sh"])
    assert flag == "windows" and any("Linux-only" in w for w in why)


def test_run_platform_sources():
    assert pp.run_platform(SimpleNamespace(platform="win32")) == "windows"
    assert pp.run_platform(SimpleNamespace(evidence_tier="ledger-cloud"), "win32") == "linux"
    # a stored lane verdict is this install's own run, never "unknown"
    assert pp.run_platform(SimpleNamespace(line="stored lane verdict: 1p/0f/0s"), "linux") == "linux"
    assert pp.run_platform(SimpleNamespace(line="x"), "darwin") is None
    assert pp.run_platform(SimpleNamespace(line="safe-merge: verified"), "linux") == "linux"
    assert pp.run_platform(SimpleNamespace(line="x"), "win32") == "windows"


@pytest.mark.parametrize("flag,ran,held", [
    (None, "linux", False), ("both", "linux", False), ("both", "windows", False),
    ("linux", "linux", False), ("windows", "windows", False),
    ("windows", "linux", True), ("linux", "windows", True), ("windows", None, False),
])
def test_gate(flag, ran, held):
    assert bool(pp.gate(flag, ran)) is held


def test_merge_hold_names_the_platform_it_needs():
    why = pp.merge_hold({"body": "Platform-safe: windows"},
                        SimpleNamespace(line="safe-merge: verified"), "linux")
    assert why == "flagged Windows safe: needs a green Windows run (this was a Linux run)"
    assert pp.merge_hold({"body": ""}, SimpleNamespace(line="x"), "linux") is None


def test_body_with_flag_replaces_or_appends():
    assert pp.body_with_flag("", "linux") == "Platform-safe: linux\n"
    assert pp.body_with_flag("Before: a", "both") == "Before: a\n\nPlatform-safe: both\n"
    out = pp.body_with_flag("x\nPlatform-safe: linux\ny", "windows")
    assert out == "x\nPlatform-safe: windows\ny" and pp.from_body(out) == "windows"
    with pytest.raises(ValueError):
        pp.body_with_flag("", "mac")


@pytest.mark.parametrize("body,want", [
    ("**Platform-safe**: windows", "windows"),
    ("> Platform safe: `linux`.", "linux"),
    ("- Platform-safe: windows-safe", "windows"),
    ("Platform-safe:\nwindows", None),               # a value never spans lines
    ("```\nPlatform-safe: windows\n```", None),        # a code sample is not a flag
    ("Platform-safe: linux\r\nmore\r\n", "linux"),
])
def test_body_spellings(body, want):
    assert pp.from_body(body) == want


def test_body_with_flag_keeps_every_other_line_and_ending():
    body = "Before: a\r\nPlatform-safe:\r\nAfter: b\r\n"
    out = pp.body_with_flag(body, "linux")
    assert out == "Before: a\r\nPlatform-safe: linux\r\nAfter: b\r\n"


def test_body_with_flag_rewrites_an_unparseable_line_and_collapses_duplicates():
    body = "x\nPlatform-safe: mac\ny\nPlatform-safe: linux\nz\n"
    assert pp.body_with_flag(body, "both") == "x\nPlatform-safe: both\ny\nz\n"


def test_body_with_flag_leaves_a_fenced_sample_alone():
    body = "```\nPlatform-safe: linux\n```\n"
    out = pp.body_with_flag(body, "windows")
    assert out.startswith(body) and out.endswith("Platform-safe: windows\n")
    assert pp.from_body(out) == "windows"


def test_pre_hold_uses_this_box():
    assert pp.pre_hold({"body": "Platform-safe: windows"}, "linux")
    assert pp.pre_hold({"body": "Platform-safe: windows"}, "win32") is None
    assert pp.pre_hold({"body": ""}, "linux") is None


def test_body_with_flag_appends_in_the_body_s_own_line_ending():
    assert pp.body_with_flag("a\r\nb\r\n", "both") == "a\r\nb\r\n\r\nPlatform-safe: both\r\n"
