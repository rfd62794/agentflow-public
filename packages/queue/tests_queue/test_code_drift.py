"""directive_queue_mcp.code_drift + hello's additive drift field
(Overseer_Loop_Hardening_Directive).

The fixture is a real git repo: a commit touching packages/ is real code
drift (`reconnect: "advised"`), a docs-only commit is bookkeeping
(`behind: 0` / `"no"`), and an answer git cannot give is `unknown` - the
heartbeat still returns either way.
"""

from pathlib import Path

from directive_queue_mcp import code_drift, mailbox_client, server
from tests_queue.conftest import run_git
from tests_queue.test_entity_tokens import _auth_as, _install


def _repo(tmp_path) -> Path:
    """A small fixture repo whose HEAD the tests move by hand."""
    root = tmp_path / "repo"
    (root / "packages" / "queue").mkdir(parents=True)
    (root / "docs").mkdir(parents=True)
    run_git(tmp_path, "init", "-q", "-b", "main", str(root))
    (root / "packages" / "queue" / "x.py").write_text("x = 1\n", encoding="utf-8")
    (root / "docs" / "D.md").write_text("# D\n", encoding="utf-8")
    run_git(root, "add", "-A")
    run_git(root, "commit", "-q", "-m", "one")
    return root


def _head(root) -> str:
    return run_git(root, "rev-parse", "HEAD").strip()


def _commit(root, path, text, msg):
    (root / path).write_text(text, encoding="utf-8")
    run_git(root, "add", "-A")
    run_git(root, "commit", "-q", "-m", msg)


# --- code_drift.drift over a fixture repo ---------------------------------------


def test_drift_over_code_paths_advises_a_reconnect(tmp_path):
    """A server loaded at sha A while A..HEAD touches packages/ is serving
    old code: behind counts the scoped commits, reconnect is advised."""
    root = _repo(tmp_path)
    loaded = _head(root)
    _commit(root, "packages/queue/x.py", "x = 2\n", "code change")
    out = code_drift.drift(root, loaded, _head(root))
    assert out == {"behind": 1, "reconnect": "advised"}


def test_docs_only_drift_never_advises(tmp_path):
    """The same A..HEAD range over docs-only commits is bookkeeping - whole-HEAD
    drift is constant on every install (queue status writes are commits)."""
    root = _repo(tmp_path)
    loaded = _head(root)
    _commit(root, "docs/D.md", "# D\n\nstatus write\n", "queue status write")
    out = code_drift.drift(root, loaded, _head(root))
    assert out == {"behind": 0, "reconnect": "no"}


def test_manifest_and_lockfile_drift_also_count(tmp_path):
    root = _repo(tmp_path)
    (root / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    run_git(root, "add", "-A")
    run_git(root, "commit", "-q", "-m", "base manifests")
    loaded = _head(root)
    _commit(root, "uv.lock", "version = 1\n", "lock bump")
    out = code_drift.drift(root, loaded, _head(root))
    assert out == {"behind": 1, "reconnect": "advised"}


def test_equal_shas_are_clean_and_missing_answers_are_none(tmp_path):
    root = _repo(tmp_path)
    head = _head(root)
    assert code_drift.drift(root, head, head) == {"behind": 0, "reconnect": "no"}
    assert code_drift.drift(root, "z" * 40, head) is None      # unreachable sha
    other = ("0" if head[0] != "0" else "1") + head[1:]
    assert code_drift.drift(tmp_path / "missing", head, other) is None  # not a repo
    assert code_drift.drift(root, None, head) is None          # no loaded stamp
    assert code_drift.drift(root, head, None) is None          # no disk stamp


def test_paths_differ_shares_the_same_scope(tmp_path):
    """doctor._code_paths_differ's contract, on the shared definition."""
    root = _repo(tmp_path)
    loaded = _head(root)
    _commit(root, "docs/D.md", "# D\n\nmore\n", "docs only")
    docs_head = _head(root)
    assert code_drift.paths_differ(root, loaded, docs_head) is False
    _commit(root, "packages/queue/x.py", "x = 2\n", "code change")
    assert code_drift.paths_differ(root, loaded, _head(root)) is True
    assert code_drift.paths_differ(tmp_path, loaded, docs_head) is None


# --- nested-cwd regression (2026-11-13 false-fresh report) ------------------------
# Both production callers - server._code_drift's hello stamp and doctor's
# _server_code_differs - hand these helpers the loaded package dir, a subdir
# deep inside the checkout, and git resolves pathspecs relative to that cwd.
# A bare `packages/` pathspec from packages/queue/directive_queue_mcp matched
# nothing, so the probes reported fresh code while main was commits ahead.
# CODE_PATHS's `:(top)` anchor is what keeps these honest; these tests fail
# against the bare-pathspec version.


def _nested_dir(root) -> Path:
    """The dir shape the real callers pass: <root>/packages/queue/
    directive_queue_mcp. Present on disk, not necessarily tracked - git -C
    only needs it inside the worktree."""
    nested = root / "packages" / "queue" / "directive_queue_mcp"
    nested.mkdir(parents=True, exist_ok=True)
    return nested


def test_drift_from_a_nested_package_dir_sees_code_changes(tmp_path):
    """The bug itself: cwd deep under packages/, a packages/ commit in
    loaded..disk must still count and advise the reconnect."""
    root = _repo(tmp_path)
    loaded = _head(root)
    _commit(root, "packages/queue/x.py", "x = 2\n", "code change")
    out = code_drift.drift(_nested_dir(root), loaded, _head(root))
    assert out == {"behind": 1, "reconnect": "advised"}


def test_drift_from_a_nested_package_dir_bookkeeping_stays_quiet(tmp_path):
    """The anchor must not widen the scope: docs-only drift still reads
    behind 0 / "no" from the nested dir."""
    root = _repo(tmp_path)
    loaded = _head(root)
    _commit(root, "docs/D.md", "# D\n\nstatus write\n", "queue status write")
    out = code_drift.drift(_nested_dir(root), loaded, _head(root))
    assert out == {"behind": 0, "reconnect": "no"}


def test_drift_from_a_nested_package_dir_invalid_revisions_are_unknown(tmp_path):
    root = _repo(tmp_path)
    head = _head(root)
    nested = _nested_dir(root)
    assert code_drift.drift(nested, "z" * 40, head) is None     # unreachable loaded
    assert code_drift.drift(nested, head, "z" * 40) is None     # unreachable disk


def test_paths_differ_from_a_nested_package_dir(tmp_path):
    """Same anchor on doctor._code_paths_differ's shared definition: real
    code drift True, bookkeeping-only False, unknown None - from the nested
    cwd."""
    root = _repo(tmp_path)
    nested = _nested_dir(root)
    loaded = _head(root)
    _commit(root, "docs/D.md", "# D\n\nmore\n", "docs only")
    docs_head = _head(root)
    assert code_drift.paths_differ(nested, loaded, docs_head) is False
    _commit(root, "packages/queue/x.py", "x = 2\n", "code change")
    assert code_drift.paths_differ(nested, loaded, _head(root)) is True
    assert code_drift.paths_differ(nested, "z" * 40, docs_head) is None


# --- server._code_drift + hello's additive keys ---------------------------------


def test_server_code_drift_reports_advised_over_a_fixture_repo(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    loaded = _head(root)
    _commit(root, "packages/queue/x.py", "x = 2\n", "code change")
    disk = _head(root)
    monkeypatch.setattr(server, "_CODE_COMMIT", loaded)
    monkeypatch.setattr(server, "_repo_head", lambda: disk)
    assert server._code_drift(root) == {"behind": 1, "reconnect": "advised"}


def test_server_code_drift_says_unknown_when_git_cannot_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_CODE_COMMIT", "a" * 40)
    monkeypatch.setattr(server, "_repo_head", lambda: "b" * 40)
    assert server._code_drift(tmp_path) == {"behind": None, "reconnect": "unknown"}
    monkeypatch.setattr(server, "_CODE_COMMIT", None)
    monkeypatch.setattr(server, "_repo_head", lambda: None)
    assert server._code_drift(tmp_path) == {"behind": None, "reconnect": "unknown"}


def _stub_mailbox(tmp_path, monkeypatch):
    """hello's mailbox half, stubbed the way test_presence does it."""
    _install(tmp_path, monkeypatch, "personal-laptop")
    tok = tmp_path / "mailbox.token"
    tok.write_text("s3cret\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_MAILBOX_HUB", "http://127.0.0.1:9")
    monkeypatch.setenv("AGENTFLOW_MAILBOX_TOKEN_FILE", str(tok))
    monkeypatch.setenv("AGENTFLOW_AGENT", "devin-overseer")
    monkeypatch.setattr(
        mailbox_client, "hello",
        lambda hubs, tok_, rec, *, transport=None:
            {**rec, "lease_expires_at": "2026-10-04T00:05:00+00:00"})


def test_hello_returns_the_additive_drift_keys(tmp_path, monkeypatch):
    """The heartbeat carries code_commit and code_drift alongside the existing
    keys; a clean server (loaded == disk) reports behind 0 / no."""
    _stub_mailbox(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "_CODE_COMMIT", "a" * 40)
    monkeypatch.setattr(server, "_repo_head", lambda: "a" * 40)
    reset = _auth_as({"entity": "devin-ide", "actor": "devin-ide-laptop",
                      "role": "worker", "install": "personal-laptop"})
    try:
        out = server.hello(kind="worker")
    finally:
        reset()
    assert out["entity"] == "devin-ide" and out["actor"] == "devin-ide-laptop"
    assert out["code_commit"] == "a" * 40
    assert out["code_drift"] == {"behind": 0, "reconnect": "no"}


def test_hello_still_returns_when_the_drift_answer_is_unknown(tmp_path, monkeypatch):
    _stub_mailbox(tmp_path, monkeypatch)
    monkeypatch.setattr(server, "_CODE_COMMIT", "a" * 40)
    monkeypatch.setattr(server, "_repo_head", lambda: "b" * 40)
    # the loaded package is the real checkout: rev-list aaa..bbb fails -> unknown
    reset = _auth_as({"entity": "devin-ide", "actor": "devin-ide-laptop",
                      "role": "client", "install": "personal-laptop"})
    try:
        out = server.hello(kind="client")
    finally:
        reset()
    assert "error" not in out
    assert out["code_drift"] == {"behind": None, "reconnect": "unknown"}
