"""The reclaim classifier's pure rules - every process tree here is synthetic
dicts; no real process is read, started or signalled (Reclaim Memory
directive). The verdict ladder is leave-first: every leave rule is checked
before ask/closeable, first match wins."""

import pytest

from agentflow_loop import reclaim_classify as rc


def _row(pid, ppid, name, cmdline="unset", mb=100.0, created=1000.0):
    return {"pid": pid, "ppid": ppid, "name": name,
            "cmdline": name if cmdline == "unset" else cmdline,
            "rss_mb": mb, "created": created}


def _catalog():
    return [
        {"id": "chrome", "label": "Google Chrome", "exes": ["chrome.exe"],
         "kind": "user", "unsaved_risk": True, "quit_cmd": None,
         "force_ok": False},
        {"id": "spotify", "label": "Spotify", "exes": ["spotify.exe"],
         "kind": "user", "unsaved_risk": False, "quit_cmd": None,
         "force_ok": True},
        {"id": "onedrive", "label": "OneDrive", "exes": ["onedrive.exe"],
         "kind": "background", "unsaved_risk": False,
         "quit_cmd": ["OneDrive.exe", "/shutdown"], "force_ok": False},
    ]


def _groups(rows, self_chain=(), catalog=None):
    return rc.classify(rows, _catalog() if catalog is None else catalog,
                       self_chain)


def _one(groups, *, app=None, label=None):
    for g in groups:
        if app is not None and g["app"] == app:
            return g
        if label is not None and g["label"].lower() == label.lower():
            return g
    raise AssertionError(f"no group for app={app} label={label}: "
                         f"{[(g['app'], g['label']) for g in groups]}")


# --- index and tree walking ------------------------------------------------

def test_index_and_ancestors_walk_the_parent_chain():
    rows = [_row(1, 0, "a.exe"), _row(2, 1, "b.exe"), _row(3, 2, "c.exe")]
    index = rc.build_index(rows)
    assert index["children"] == {1: [2], 2: [3]}
    assert rc.ancestors(3, index) == [2, 1]
    assert rc.ancestors(1, index) == []


def test_ancestors_are_cycle_safe():
    """A stale ppid pointing backwards loops forever without the seen set."""
    rows = [_row(1, 2, "a.exe"), _row(2, 1, "b.exe")]
    index = rc.build_index(rows)
    assert rc.ancestors(1, index) == [2]


# --- grouping ---------------------------------------------------------------

def test_a_catalog_app_tree_groups_under_its_topmost_exe():
    rows = [_row(5, 0, "explorer.exe"),
            _row(10, 5, "chrome.exe"),
            _row(11, 10, "chrome.exe"),
            _row(12, 10, "chrome.exe", mb=50)]
    groups = _groups(rows)
    chrome = _one(groups, app="chrome")
    assert chrome["root_pid"] == 10 and chrome["pids"] == [10, 11, 12]
    assert chrome["count"] == 3 and chrome["mb"] == 250.0
    assert _one(groups, label="explorer.exe")["app"] is None


def test_a_non_catalog_tree_reports_under_its_root_exe():
    rows = [_row(1, 0, "explorer.exe"),
            _row(2, 1, "claude.exe", mb=3000),
            _row(3, 2, "claude.exe", mb=600)]
    g = _one(_groups(rows), label="claude.exe")
    assert g["app"] is None and g["pids"] == [2, 3] and g["mb"] == 3600.0


def test_same_name_non_catalog_trees_merge_into_one_group():
    rows = [_row(1, 0, "python.exe", cmdline="python a.py"),
            _row(2, 0, "python.exe", cmdline="python b.py", mb=300)]
    g = _one(_groups(rows), label="python.exe")
    assert g["pids"] == [1, 2] and g["mb"] == 400.0
    assert sorted(g["roots"]) == [1, 2]


# --- leave: automation descent ------------------------------------------------

@pytest.mark.parametrize("driver", ["chromedriver.exe", "geckodriver.exe",
                                    "msedgedriver.exe"])
def test_a_driver_owned_catalog_app_is_leave(driver):
    """The 2026-11-09 laptop case: Chrome under a driver under an elevated
    python is a background job's browser, not the user's."""
    rows = [_row(1, 0, "python.exe", cmdline=None),
            _row(2, 1, driver, cmdline=f"{driver} --port=9515"),
            _row(3, 2, "chrome.exe"),
            _row(4, 3, "chrome.exe")]
    chrome = _one(_groups(rows), app="chrome")
    assert chrome["verdict"] == "leave"
    assert "automation job" in chrome["reason"] and driver in chrome["reason"]


def test_a_playwright_cmdline_ancestor_is_leave():
    rows = [_row(1, 0, "node.exe", cmdline="node playwright test"),
            _row(2, 1, "chrome.exe")]
    chrome = _one(_groups(rows), app="chrome")
    assert chrome["verdict"] == "leave" and "automation job" in chrome["reason"]


# --- leave: unreadable owner / system / harness / agents ------------------------

def test_an_unreadable_command_line_is_leave():
    rows = [_row(1, 0, "spotify.exe", cmdline=None)]
    g = _one(_groups(rows), app="spotify")
    assert g["verdict"] == "leave" and "unreadable" in g["reason"]


def test_windows_services_and_service_children_are_leave():
    rows = [_row(1, 0, "services.exe"),
            _row(2, 1, "svchost.exe"),
            _row(3, 1, "helper.exe")]
    groups = _groups(rows)
    for label in ("services.exe", "svchost.exe", "helper.exe"):
        g = _one(groups, label=label)
        assert g["verdict"] == "leave", label
        assert "Windows service" in g["reason"], label


@pytest.mark.parametrize("cmd", ["agentflow tick", "directive_queue_mcp serve",
                                 "directive-queue run", "devin_cli_mcp serve",
                                 "python -m mcp_probe",
                                 "python -m pytest -q", "uv run verify",
                                 "agentflow dispatch run",
                                 "work C:\\x\\.worktrees\\y"])
def test_harness_command_lines_are_leave(cmd):
    rows = [_row(1, 0, "python.exe", cmdline=cmd)]
    g = _one(_groups(rows), label="python.exe")
    assert g["verdict"] == "leave"
    assert "AgentFlow" in g["reason"]


# --- leave: the caller's own chain --------------------------------------------

def test_a_pid_in_self_chain_makes_its_whole_group_leave():
    rows = [_row(50, 0, "powershell.exe"),
            _row(51, 50, "python.exe", cmdline="python worker.py"),
            _row(52, 51, "python.exe", cmdline="python child.py")]
    g = _one(_groups(rows, self_chain={50, 51, 52}), label="powershell.exe")
    assert g["verdict"] == "leave" and "ancestor chain" in g["reason"]


def test_self_chain_leave_beats_a_catalog_verdict():
    rows = [_row(1, 0, "spotify.exe")]
    g = _one(_groups(rows, self_chain={1}), app="spotify")
    assert g["verdict"] == "leave"


# --- leave: Claude/Devin and everything uncatalogued -----------------------------

@pytest.mark.parametrize("name", ["claude.exe", "devin.exe"])
def test_agent_trees_are_reported_leave(name):
    rows = [_row(1, 0, name), _row(2, 1, name)]
    g = _one(_groups(rows), label=name)
    assert g["verdict"] == "leave" and "Claude/Devin" in g["reason"]
    assert g["mb"] == 200.0                       # still reported with its memory


def test_an_uncatalogued_app_is_leave():
    rows = [_row(1, 0, "notepad.exe", cmdline="notepad.exe")]
    g = _one(_groups(rows), label="notepad.exe")
    assert g["verdict"] == "leave" and "not in the reclaim catalog" in g["reason"]


# --- ask / closeable -------------------------------------------------------------

def test_ask_vs_closeable():
    rows = [_row(1, 0, "chrome.exe"), _row(2, 0, "spotify.exe")]
    groups = _groups(rows)
    chrome = _one(groups, app="chrome")
    assert chrome["verdict"] == "ask" and "unsaved" in chrome["reason"]
    assert _one(groups, app="spotify")["verdict"] == "closeable"


def test_a_leave_rule_beats_ask():
    rows = [_row(1, 0, "chromedriver.exe"), _row(2, 1, "chrome.exe")]
    assert _one(_groups(rows), app="chrome")["verdict"] == "leave"


def test_onedrive_is_closeable():
    rows = [_row(1, 0, "onedrive.exe",
                 cmdline='"C:\\Program Files\\Microsoft OneDrive\\OneDrive.exe"'
                         " /background")]
    assert _one(_groups(rows), app="onedrive")["verdict"] == "closeable"


# --- direct automation launches ----------------------------------------------

@pytest.mark.parametrize("flag", ["--remote-debugging-port=9222",
                                  "--remote-debugging-pipe", "--enable-automation",
                                  "--headless=new", "--test-type"])
def test_chrome_launched_with_automation_flags_is_leave(flag):
    rows = [_row(1, 0, "python.exe"),
            _row(2, 1, "chrome.exe", cmdline=f"chrome.exe {flag}")]
    g = _one(_groups(rows), app="chrome")
    assert g["verdict"] == "leave" and "automation flags" in g["reason"]


def test_ordinary_user_chrome_is_still_ask():
    rows = [_row(1, 0, "explorer.exe"),
            _row(2, 1, "chrome.exe", cmdline="chrome.exe --profile-directory=Default")]
    assert _one(_groups(rows), app="chrome")["verdict"] == "ask"


def test_harness_needles_apply_to_ancestor_command_lines():
    rows = [_row(1, 0, "python.exe", cmdline="python -m agentflow_loop dispatch"),
            _row(2, 1, "chrome.exe")]
    g = _one(_groups(rows), app="chrome")
    assert g["verdict"] == "leave" and "descends from python.exe" in g["reason"]
