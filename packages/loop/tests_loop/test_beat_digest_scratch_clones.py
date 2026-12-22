"""The beat digest's repo scan: a scratch clone of a sibling with no resolvable
slug, or an unreadable folder, is a finding for that one entry - never "no slug
for N of M checkouts" aborting prs/pushes for the whole workspace. A known repo
is never skipped."""

from pathlib import Path

from agentflow_loop import beat_digest

from .test_beat_digest import _net_seams

PROBE = "examplemcp-verify-probe"
NAMES = ("ExampleMCP", PROBE, "Other")
INDEX = "| Repo | What |\n|---|---|\n| `ExampleMCP` | x |\n| `Other` | y |\n"


def _slug(path):
    return None if Path(path).name == PROBE else f"acct/{Path(path).name}"


def _git(urls):
    def git(repo, *args):
        if args == ("remote",):
            return (0, "origin")
        if args == ("remote", "-v"):
            url = urls.get(Path(repo).name)
            return (0, f"origin\t{url} (fetch)\norigin\t{url} (push)" if url else "")
        return (0, "")
    return git


def _index(st, text=INDEX):
    (st.workspace / "Agents").mkdir(exist_ok=True)
    (st.workspace / "Agents" / "REPOS.md").write_text(text, encoding="utf-8")


def _seams(tmp_path, monkeypatch, url, *, index=INDEX, names=NAMES, **kw):
    ws = tmp_path / "ws"
    st, sm, calls = _net_seams(
        tmp_path, monkeypatch, names=names, slug=kw.pop("slug", _slug),
        git=kw.pop("git", None) or _git({PROBE: url.format(ws=str(ws).replace("\\", "/"))
                                         if url else None}))
    if index is None:
        (st.workspace / "Agents" / "REPOS.md").unlink()      # _net_seams wrote one
    else:
        _index(st, index)
    return st, sm


def test_scratch_clone_of_a_sibling_is_a_finding_and_the_scan_completes(tmp_path, monkeypatch):
    st, sm = _seams(tmp_path, monkeypatch, "{ws}/ExampleMCP")
    out = beat_digest.digest(st, sm)
    assert out["unknown"] == []
    assert set(sm.prs()) == {"ExampleMCP", "Other"}
    assert set(sm.heads()) == {"ExampleMCP", "Other"}
    # the operator line, in the digest itself
    assert out["sources"]["repos"] == [
        f"scan: skipped 1 unregistered checkout: {PROBE}"]
    assert f"scan: skipped 1 unregistered checkout: {PROBE}" in out["lines"]
    # a finding is a change of set, not a standing alarm
    again = beat_digest.digest(st, sm)
    assert again["nothing_new"] is True and again["sources"]["repos"] == []


def test_digest_line_carries_unregistered_and_unreadable_together(tmp_path, monkeypatch):
    names = ("ExampleMCP", PROBE, "Other", "locked")
    st, sm = _seams(tmp_path, monkeypatch, "{ws}/ExampleMCP", names=names)
    real_exists = Path.exists

    def exists(self):
        if self == st.workspace / "locked" / ".git":
            raise PermissionError("denied")
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", exists)
    out = beat_digest.digest(st, sm)
    assert out["unknown"] == []
    assert out["sources"]["repos"] == [
        f"scan: skipped 1 unregistered checkout: {PROBE}; 1 unreadable: locked"]


def test_an_indexed_repo_with_no_slug_stays_unknown_not_skipped(tmp_path, monkeypatch):
    st, sm = _seams(tmp_path, monkeypatch, "{ws}/ExampleMCP",
                    index=INDEX + f"| `{PROBE}` | indexed |\n")
    out = beat_digest.digest(st, sm)
    assert set(out["unknown"]) == {"prs", "pushes"}
    assert "no slug for 1 of 3" in out["sources"]["prs"][0]


def test_an_unusable_index_fails_open(tmp_path, monkeypatch):
    """No index (or no rows): nothing is proven unregistered, so the repo is
    kept and prs/pushes stay unknown exactly as before."""
    for i, index in enumerate((None, "", "garbled")):
        st, sm = _seams(tmp_path / str(i), monkeypatch,
                        "{ws}/ExampleMCP", index=index)
        out = beat_digest.digest(st, sm)
        assert set(out["unknown"]) == {"prs", "pushes"}, index
        # and the operator is told the rule is off
        assert any(line.startswith("scan: repo index unusable (")
                   for line in out["sources"]["repos"]), index


def test_a_remote_that_is_not_a_sibling_clone_stays_unknown(tmp_path, monkeypatch):
    for i, url in enumerate(["https://gitlab.com/acct/probe.git",
                             "https://github.com/acct/probe.git",
                             "git@ghe.corp:acct/probe.git",
                             "git@alias-via-included-config:acct/probe.git",
                             "C:/mirrors/probe.git", "//server/share/probe.git",
                             "{ws}/NotACheckout"]):
        st, sm = _seams(tmp_path / str(i), monkeypatch, url)
        out = beat_digest.digest(st, sm)
        assert set(out["unknown"]) == {"prs", "pushes"}, url


def test_a_failed_remote_read_is_never_proof_of_unregistered(tmp_path, monkeypatch):
    def git(repo, *args):
        return (-1, "") if args == ("remote", "-v") else _git({})(repo, *args)
    st, sm = _seams(tmp_path, monkeypatch, None, git=git)
    out = beat_digest.digest(st, sm)
    assert set(out["unknown"]) == {"prs", "pushes"}


def test_unreadable_folder_is_a_finding_not_a_crash(tmp_path, monkeypatch):
    st, sm, _ = _net_seams(tmp_path, monkeypatch, names=("A", "B"))
    real_exists = Path.exists

    def exists(self):
        if self == st.workspace / "B" / ".git":
            raise PermissionError("denied")
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", exists)
    out = beat_digest.digest(st, sm)
    assert out["unknown"] == []
    assert set(sm.prs()) == {"A"}
    assert out["sources"]["repos"] == ["scan: 1 unreadable: B"]


def test_indexed_agentflow_verify_repo_is_scanned_and_not_hidden_downstream(tmp_path, monkeypatch):
    """Prefix rule is hidden by name (pre-existing) unless the index lists it;
    when listed, scan AND the downstream filters agree."""
    names = ("A", "agentflow-verify-tools")
    st, sm, _ = _net_seams(tmp_path / "plain", monkeypatch, names=names,
                           index_names=("A",))
    assert set(sm.prs()) == {"A"}
    st2, sm2, _ = _net_seams(tmp_path / "indexed", monkeypatch, names=names,
                             index_names=("A",))
    _index(st2, "| `agentflow-verify-tools` | real |\n| `A` | a |\n")
    sm2.queue_rows = lambda: {"review": {"agentflow-verify-tools/d.md"},
                              "blocked": set(), "held": set()}
    out = beat_digest.digest(st2, sm2)
    assert set(sm2.prs()) == {"A", "agentflow-verify-tools"}
    assert any("agentflow-verify-tools/d.md" in line for line in out["sources"]["review"])


def test_doctor_carries_the_scan_findings_row(tmp_path):
    from types import SimpleNamespace

    from agentflow_loop import doctor
    ws = tmp_path / "ws"
    (ws / "Agents").mkdir(parents=True)
    (ws / "Agents" / "REPOS.md").write_text(INDEX, encoding="utf-8")
    for name, url in (("ExampleMCP", "https://github.com/a/C.git"),
                      (PROBE, str(ws / "ExampleMCP"))):
        (ws / name / ".git").mkdir(parents=True)
        (ws / name / ".git" / "config").write_text(
            f'[remote "origin"]\n\turl = {url}\n', encoding="utf-8")
    rows = doctor.workspace_excluded_checks(SimpleNamespace(workspace=ws))
    assert (False, f"workspace-scan-findings: scan: skipped 1 unregistered checkout: {PROBE}") in rows


def test_doctor_shows_an_unusable_index_as_its_own_row(tmp_path):
    from types import SimpleNamespace

    from agentflow_loop import doctor
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "ExampleMCP" / ".git").mkdir(parents=True)
    rows = doctor.workspace_excluded_checks(SimpleNamespace(workspace=ws))
    assert (True, "workspace-repo-index: scan: repo index unusable (missing); "
                  "unregistered-checkout rule off") in rows
