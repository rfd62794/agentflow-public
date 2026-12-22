"""The browser-open leak audit (Chrome_Watchdog_Browser_Leak_Directive,
2026-10-11): every spawn that could exec a browser-opening child (aider's
check_and_open_urls -> io.offer_url -> webbrowser.open is the known one)
must run with runner.NO_BROWSER_ENV - the BROWSER no-op that turns
webbrowser.open into a command that exits 0 having opened nothing.

The fix lives one level up: clean_env() exports the pair, so every child env
built on it (runner.launch, free_run's aider, the overseer's devin and ACP
children, provisioning steps) is covered whether or
not the spawn site remembered to merge it itself. The loop-side paths are
asserted in tests_loop/test_no_browser_env.py; these are the queue side's.
"""

from directive_queue_mcp import runner


def _assert_no_browser(env):
    for key, value in runner.NO_BROWSER_ENV.items():
        assert env[key] == value


def test_clean_env_exports_the_browser_noop(monkeypatch):
    """Even a real BROWSER in the parent's env is overridden - a dispatched
    tree must never reach one."""
    monkeypatch.setenv("BROWSER", "firefox")
    monkeypatch.delenv("AIDER_DETECT_URLS", raising=False)
    _assert_no_browser(runner.clean_env())


def test_setup_env_keeps_the_browser_noop(monkeypatch):
    """setup_env() is clean_env plus overrides: a provisioning step's children
    get the same guard as the run itself."""
    monkeypatch.setenv("BROWSER", "firefox")
    env = runner.setup_env()
    _assert_no_browser(env)
    assert env["UV_LINK_MODE"] == "copy"

