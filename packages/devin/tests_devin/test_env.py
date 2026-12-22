import os
from devin_cli_mcp import env


def test_clean_env_strips_the_controller_virtualenv(monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", r"C:\GitHub\DirectiveQueueMCP\.venv")
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join(
            [
                r"C:\GitHub\DirectiveQueueMCP\.venv\Scripts",
                r"C:\Python314",
                r"C:\Windows\system32",
            ]
        ),
    )
    result = env.clean_env()
    assert "VIRTUAL_ENV" not in result
    assert ".venv" not in result["PATH"]
    assert r"C:\Python314" in result["PATH"]
    assert r"C:\Windows\system32" in result["PATH"]


def test_clean_env_strips_any_dot_venv_even_without_virtual_env_set(monkeypatch):
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setenv("PATH", os.pathsep.join([r"C:\other\.venv\Scripts", r"C:\Python314"]))
    result = env.clean_env()
    assert ".venv" not in result["PATH"]


def test_clean_env_drops_python_home_and_startup(monkeypatch):
    monkeypatch.setenv("PYTHONHOME", r"C:\somewhere")
    monkeypatch.setenv("PYTHONSTARTUP", r"C:\startup.py")
    result = env.clean_env()
    assert "PYTHONHOME" not in result
    assert "PYTHONSTARTUP" not in result


def test_clean_env_survives_a_missing_path(monkeypatch):
    monkeypatch.delenv("PATH", raising=False)
    assert "PATH" not in env.clean_env()


def test_clean_env_drops_python_path(monkeypatch):
    """PYTHONPATH leaks the controller's modules into the child just as surely as
    its virtualenv does. The venv leak cost three dead runs on 2026-09-19; this is
    the same failure with a different variable name, closed before it bites."""
    monkeypatch.setenv("PYTHONPATH", r"C:\GitHub\DirectiveQueueMCP")
    assert "PYTHONPATH" not in env.clean_env()


def test_clean_env_exports_the_browser_noop(monkeypatch):
    """The same guard runner.NO_BROWSER_ENV gives a dispatch: a harness child's
    webbrowser.open becomes a command that exits 0 having opened nothing
    (Chrome_Watchdog_Browser_Leak, 2026-10-11)."""
    monkeypatch.setenv("BROWSER", "firefox")
    monkeypatch.delenv("AIDER_DETECT_URLS", raising=False)
    result = env.clean_env()
    assert result["BROWSER"] == ("cmd /c exit 0" if os.name == "nt" else "true")
    assert result["AIDER_DETECT_URLS"] == "false"
