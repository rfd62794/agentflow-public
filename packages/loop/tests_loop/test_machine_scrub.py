"""machine_scrub: the category map, the Chrome role/automation parse and the
scrub() exit gate (Machine_Sampler_Directive). Synthetic data only - no real
processes, no real command lines."""

import json

from agentflow_loop import machine_scrub as ms


def test_default_categories():
    assert ms.category("chrome.exe") == "browser"
    assert ms.category("code.exe") == "ide"
    assert ms.category("slack.exe") == "comms"
    assert ms.category("spotify.exe") == "media"
    assert ms.category("python.exe") == "harness"
    assert ms.category("node.exe") == "harness"


def test_unmapped_is_other():
    assert ms.category("secretproject.exe") == "other"
    assert ms.category("") == "other"


def test_profile_apps_override_wins():
    assert ms.category("odd.exe", overrides={"odd.exe": "media"}) == "media"
    # an override value outside the vocabulary is ignored, not stored
    assert ms.category("chrome.exe",
                       overrides={"chrome.exe": "bogus"}) == "browser"


def test_game_rules():
    assert ms.category("mygame.exe", game_names={"mygame.exe"}) == "game"
    assert ms.category("launcher.exe", is_game_path=True) == "game"


def test_chrome_flags_allowlists_type_and_drops_the_line():
    flags = ms.chrome_flags(
        '"C:\\Program Files\\Google\\chrome.exe" --type=renderer '
        "--user-data-dir=C:\\Users\\someone https://x")
    assert flags == {"type": "renderer", "automation": False}
    # a --type= outside the allow-list is not a role; the two markers are booleans
    assert ms.chrome_flags("chrome --type=evil-token")["type"] is None
    assert ms.chrome_flags("chrome --headless=new") == \
        {"type": None, "automation": True}
    assert ms.chrome_flags("chrome --remote-debugging-port=9")["automation"]
    assert not ms.chrome_flags("")["automation"]


def test_automation_pids_marks_roots_and_descendants():
    procs = {10: (1, True), 11: (10, False), 12: (11, False), 20: (1, False)}
    assert ms.automation_pids(procs) == {10, 11, 12}


def test_scrub_whitelists_fields():
    row = ms.scrub({"cycle_ms": 9.9,
                    "total": {"cpu": 5.0, "ram_used_mb": 100,
                              "ram_free_mb": 50, "kernel_path": "C:\\x"},
                    "groups": [{"app": "chrome.exe", "cat": "browser", "n": 2,
                                "cpu": 1.0, "rss_mb": 10,
                                "cmdline": "--type=x --flag"}],
                    "chrome": {"browser": 1, "child": 1, "gpu_proc": 0,
                               "windows": 1, "tab_proxy": 1, "automation": 0,
                               "title": "inbox"},
                    "gpu": {"util": 3, "vram_mb": 9},
                    "note": "drop me"})
    text = json.dumps(row)
    assert set(row) == {"cycle_ms", "total", "groups", "chrome", "gpu"}
    assert set(row["groups"][0]) == {"app", "cat", "n", "cpu", "rss_mb"}
    assert "C:\\x" not in text and "--type=x" not in text
    assert "inbox" not in text and "drop me" not in text


def test_scrub_forces_other_names():
    row = ms.scrub({"groups": [{"app": "secretproject.exe", "cat": "other",
                                "n": 1, "cpu": 0, "rss_mb": 5}]})
    assert row["groups"] == [{"app": "other", "cat": "other", "n": 1,
                              "cpu": 0.0, "rss_mb": 5.0}]


def test_scrub_rejects_unsafe_app_names():
    """Anything that is not shaped like an exe base name - a path, a URL, a
    window title, a long token - collapses to 'other' even when a hostile
    caller tagged it with a real category."""
    for hostile in ("C:\\Users\\someone\\tool.exe", "https://evil.example/x",
                    "Quarterly Report - Word", "tk_" + "a1" * 40):
        row = ms.scrub({"groups": [{"app": hostile, "cat": "browser",
                                    "n": 1, "cpu": 0, "rss_mb": 1}]})
        assert row["groups"][0]["app"] == "other"
        assert row["groups"][0]["cat"] == "other"
        assert hostile not in json.dumps(row)


def test_scrub_hostile_canaries():
    """The directive's privacy test: a raw intermediate carrying a URL, a
    C:\\Users path, a window title, a token in an argument and an unmapped
    exe name yields a serialized row containing none of them."""
    canaries = ("https://internal.example/secret?token=t0k3n_aaaabbbbcccc",
                "C:\\Users\\robert\\Documents\\private",
                "Quarterly Report - Word",
                "tk_live_a1b2c3d4e5f6",
                "secretproject.exe")
    raw = {"cycle_ms": 4.0,
           "total": {"cpu": 1.0, "ram_used_mb": 100, "ram_free_mb": 50},
           "groups": [
               {"app": "chrome.exe", "cat": "browser", "n": 1, "cpu": 0,
                "rss_mb": 1, "cmdline": f"chrome {canaries[0]}"},
               {"app": canaries[1] + "\\tool.exe", "cat": "other",
                "n": 1, "cpu": 0, "rss_mb": 1},
               {"app": canaries[2], "cat": "other", "n": 1, "cpu": 0,
                "rss_mb": 1},
               {"app": "runner.exe", "cat": "harness", "n": 1, "cpu": 0,
                "rss_mb": 1, "arg": canaries[3]},
               {"app": canaries[4], "cat": "other", "n": 1, "cpu": 0,
                "rss_mb": 1}],
           "chrome": {"browser": 1, "child": 2, "gpu_proc": 0, "windows": 1,
                      "tab_proxy": 2, "automation": 0, "title": canaries[2]}}
    text = json.dumps(ms.scrub(raw))
    for canary in canaries:
        assert canary not in text
