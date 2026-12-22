"""shell_overview: fail-soft collect() and the plain-text render()."""

from types import SimpleNamespace

from agentflow_loop import shell_overview as so
from agentflow_loop.shell_liveness import Liveness


def _settings(tmp_path):
    return SimpleNamespace(state_dir=tmp_path / "state", workspace=tmp_path / "ws",
                           name="test-install", protected=frozenset())


def _ok_sources(**over):
    """Every source healthy; override per test."""
    base = dict(
        supervisor=lambda: Liveness(pid=4242, alive=True, heartbeat_age_s=4.0,
                                    stale=False),
        queue=lambda: {"In progress": ["A.md", "B.md"], "Review": ["C.md"]},
        runs=lambda: {"live": ["R/Run.md (devin)"], "ghosts": ["R/Gone.md"]},
        mail=lambda: 3,
        power=lambda: "normal · agents 4 · ram floor 1.5 GB · cpu ceiling 90%",
        budget=lambda: ["claude: ok", "devin: paused (runs 9/0)"],
        needs_judgment=lambda: ["decision: Foo.md", "wake: dead_run devin s1"],
        digest=lambda: "nothing new (2026-10-05T10:00:00+00:00)",
    )
    base.update(over)
    return SimpleNamespace(**base)


def _boom(reason="kaboom"):
    def fn():
        raise RuntimeError(reason)
    return fn


def test_renders_with_every_source_down(tmp_path):
    """Every source raising -> every section 'unavailable', no exception, and
    the supervisor line is still present."""
    down = SimpleNamespace(**{name: _boom(f"{name} dead") for name in (
        "supervisor", "queue", "runs", "mail", "power", "budget",
        "needs_judgment", "digest")})
    text = so.render(so.collect(_settings(tmp_path), sources=down))
    assert "supervisor: unavailable" in text
    for label in ("queue", "runs", "mail", "power", "budget",
                  "needs-judgment", "digest"):
        assert f"{label}: unavailable" in text


def test_one_source_failure_is_isolated(tmp_path):
    sources = _ok_sources(queue=_boom("scan died"))
    text = so.render(so.collect(_settings(tmp_path), sources=sources))
    assert "queue: unavailable (RuntimeError: scan died)" in text
    assert "mail: 3 unread" in text                      # the rest still draw
    assert "supervisor: alive (pid 4242)" in text
    assert "digest: nothing new" in text


def test_renders_all_sections_from_fakes(tmp_path):
    text = so.render(so.collect(_settings(tmp_path), sources=_ok_sources()), width=120)
    assert text.splitlines()[0].startswith("agentflow up")
    assert "supervisor: alive (pid 4242) · heartbeat 4s ago" in text
    assert "queue: 3 · 2 In progress · 1 Review" in text
    assert "In progress: A.md" in text
    assert "runs: 1 live · 1 ghosts" in text
    assert "R/Run.md (devin)" in text and "ghost: R/Gone.md" in text
    assert "mail: 3 unread" in text
    assert "power: normal · agents 4" in text
    assert "budget: claude: ok" in text and "devin: paused (runs 9/0)" in text
    assert "needs-judgment: 2" in text and "decision: Foo.md" in text
    assert "digest: nothing new (2026-10-05T10:00:00+00:00)" in text


def test_supervisor_not_running_and_stale_lines(tmp_path):
    off = _ok_sources(supervisor=lambda: Liveness(pid=None, alive=False,
                                                  heartbeat_age_s=None, stale=False))
    text = so.render(so.collect(_settings(tmp_path), sources=off))
    assert "supervisor: not running (pulse task is the backstop)" in text
    stale = _ok_sources(supervisor=lambda: Liveness(pid=1, alive=True,
                                                    heartbeat_age_s=400.0, stale=True))
    text = so.render(so.collect(_settings(tmp_path), sources=stale))
    assert "STALE" in text


def test_digest_unavailable_when_never_run(tmp_path):
    sources = _ok_sources(digest=lambda: so.Unavailable("no digest yet"))
    text = so.render(so.collect(_settings(tmp_path), sources=sources))
    assert "digest: unavailable (no digest yet)" in text


def test_render_clips_to_width(tmp_path):
    text = so.render(so.collect(_settings(tmp_path), sources=_ok_sources()), width=40)
    assert all(len(line) <= 40 for line in text.splitlines())
