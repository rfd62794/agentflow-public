"""Tests for the onboarder facts schema and scanner (directive 3a-3c).

Every test drives scan_facts through a FakeGit seam (canned answers, records
every show() path) except the last, which builds a real tiny repo in tmp_path
and reads it through SubprocessGitReader.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

import agentflow_agents.onboarder_facts as facts_mod
import agentflow_agents.onboarder_git as git_mod
import agentflow_agents.onboarder_refcheck as refcheck_mod
from agentflow_agents.onboarder_facts import FactsReport, scan_facts
from agentflow_agents.onboarder_git import CommitRow, SubprocessGitReader
from tests_agents.conftest import run_git

NOW = datetime(2026, 10, 24, tzinfo=timezone.utc)


def row(hash_: str, iso: str, subject: str, author: str = "Robert") -> CommitRow:
    return CommitRow(hash_, iso, author, subject)


class FakeGit:
    """GitReader fake: canned answers, logs every show() path it is asked for."""

    def __init__(self, tree=(), blobs=None, commits=(), files=()):
        self.tree = list(tree)
        self.blobs = dict(blobs or {})
        self.commits = list(commits)
        self.files = list(files)
        self.shown: list[str] = []

    def ls_tree(self, ref: str) -> list[str]:
        return list(self.tree)

    def show(self, ref: str, path: str) -> bytes:
        self.shown.append(path)
        return self.blobs[path]

    def log(self, ref: str) -> list[CommitRow]:
        return list(self.commits)

    def log_files(self, ref: str, limit: int) -> list[tuple[str, list[str]]]:
        return self.files[:limit]


H1 = row("aa11aa22aa11aa22aa11aa22aa11aa22aa11aa22",
         "2026-09-15T10:00:00+00:00", "first real work")
H2 = row("bb33bb44bb33bb44bb33bb44bb33bb44bb33bb44",
         "2026-10-10T10:00:00+00:00", "second real work", "Ada")
Q1 = row("cc55cc66cc55cc66cc55cc66cc55cc66cc55cc66",
         "2026-10-20T10:00:00+00:00", "Queue: commit pending status write", "agentflow")


def test_queue_commits_are_bookkeeping_not_activity():
    """A repo whose newest commit is `Queue:` reports the newest *human* commit."""
    git = FakeGit(
        tree=["src/a.py", "src/b.py"],
        blobs={"src/a.py": b"x\n", "src/b.py": b"y\n"},
        commits=[Q1, H2, H1],
        files=[
            (Q1.hash, ["docs/directives/d.md"]),
            (H2.hash, ["src/a.py", "src/b.py"]),
            (H1.hash, ["src/a.py"]),
        ],
    )
    r = scan_facts(git, "Demo", now=NOW)
    assert r.commits.human_count == 2
    assert r.commits.bookkeeping_count == 1
    assert r.head == Q1.hash                    # newest overall, incl. Queue:
    assert r.commits.last_human == H2           # newest non-Queue commit
    assert r.commits.first_human == H1
    assert r.commits.idle_days == 13            # 2026-10-10T10:00 -> 2026-10-24T00:00
    assert r.commits.cadence == [1, 1, 0, 0, 0, 0]
    assert r.authors == {"Ada": 1, "Robert": 1}  # the Queue author is absent
    assert [m.path for m in r.most_changed] == ["src/a.py", "src/b.py"]
    assert "docs/directives/d.md" not in {m.path for m in r.most_changed}


def test_repo_with_only_queue_commits_reports_no_human_facts():
    git = FakeGit(commits=[Q1, row("dd77dd77dd77dd77dd77dd77dd77dd77dd77dd77",
                                   "2026-10-01T00:00:00+00:00",
                                   "Queue: earlier bookkeeping", "agentflow")])
    r = scan_facts(git, "Empty", now=NOW)
    assert r.commits.human_count == 0
    assert r.commits.bookkeeping_count == 2
    assert r.commits.last_human is None
    assert r.commits.first_human is None
    assert r.commits.idle_days is None
    assert r.authors == {}
    assert "cadence" in r.unknown
    assert "idle_days" in r.unknown


SKIP_PATHS = [
    ".env", "config/.env.local", "certs/site.pem", "certs/tls.key",
    ".ssh/id_rsa", ".ssh/id_rsa.pub", "aws/credentials.ini",
    "app/secrets.py", "vault/secret.yaml", "api/token.json",
    "mail/msg.eml", "mail/archive.mbox", "inbound/inbox.py",
    "data/mock-inbox.json", "secrets/token.json", "secret/keys.yaml",
    "credentials/db.json",
]


def test_skip_list_paths_are_listed_never_read():
    live = {"src/main.py": b"# hi\n", "README.md": b"demo\n"}
    git = FakeGit(tree=SKIP_PATHS + sorted(live), blobs=dict(live))
    r = scan_facts(git, "S", now=NOW)
    skipped = {s.path: s.reason for s in r.skipped}
    assert skipped.keys() == set(SKIP_PATHS)
    assert all(skipped[p] for p in SKIP_PATHS)      # every one has a reason
    assert "data/mock-inbox.json" in skipped
    assert "secrets/token.json" in skipped
    assert not set(git.shown) & set(SKIP_PATHS)     # show never called for them
    assert sorted(git.shown) == sorted(live)
    assert r.languages == {"md": 1, "py": 1}         # skipped paths excluded
    assert r.test_files == []
    assert r.dependency_files == []


def test_oversize_and_undecodable_blobs_land_in_unknown():
    git = FakeGit(
        tree=["big.txt", "bin.dat", "small.txt"],
        blobs={
            "big.txt": b"x" * (200 * 1024 + 1),
            "bin.dat": b"\xff\xfe\x00\x01\x89PNG",
            "small.txt": b"# TODO: wire it up\n",
        },
    )
    r = scan_facts(git, "B", now=NOW)
    assert "todo_scan:big.txt" in r.unknown
    assert "todo_scan:bin.dat" in r.unknown
    assert r.todo_count == 1                          # only small.txt scanned
    assert [(h.path, h.line) for h in r.todo_hits] == [("small.txt", 1)]


def test_same_seam_and_clock_give_byte_identical_json_and_roundtrip():
    def make():
        return FakeGit(
            tree=["main.py", "pyproject.toml", "tests/test_x.py"],
            blobs={
                "main.py": b"import x  # FIXME\n",
                "pyproject.toml": b"[project.scripts]\nfoo = 'pkg:main'\n",
                "tests/test_x.py": b"def test_x(): pass\n",
            },
            commits=[Q1, H2, H1],
            files=[(Q1.hash, ["z.md"]), (H2.hash, ["main.py"]), (H1.hash, ["main.py"])],
        )

    a = scan_facts(make(), "R", now=NOW)
    b = scan_facts(make(), "R", now=NOW)
    assert a.to_json() == b.to_json()
    back = FactsReport.from_json(a.to_json())
    assert back == a
    assert back.to_json() == a.to_json()


def test_entry_points_files_pyproject_scripts_and_package_keys():
    pyproject = (
        "[project]\nname = 'x'\n\n[project.scripts]\n"
        "foo = 'pkg.cli:main'\nbar-baz = 'pkg.cli:other'\n\n[tool.x]\nk = 1\n"
    ).encode()
    package = (
        '{\n  "name": "x",\n  "main": "index.js",\n'
        '  "bin": {"x": "cli.js"},\n  "domain": "no"\n}\n'
    ).encode()
    git = FakeGit(
        tree=["main.py", "services/api/app.py", "pkg/sub/manage.py",
              "src/run.py", "pyproject.toml", "package.json"],
        blobs={
            "main.py": b"\n", "services/api/app.py": b"\n",
            "pkg/sub/manage.py": b"\n", "src/run.py": b"\n",
            "pyproject.toml": pyproject, "package.json": package,
        },
    )
    r = scan_facts(git, "E", now=NOW)
    got = {(e.path, e.line, e.kind) for e in r.entry_points}
    assert ("main.py", 1, "file") in got
    assert ("services/api/app.py", 1, "file") in got
    assert ("pkg/sub/manage.py", 1, "file") in got
    assert ("pyproject.toml", 5, "console_script") in got
    assert ("pyproject.toml", 6, "console_script") in got
    assert ("package.json", 3, "package_main") in got
    assert ("package.json", 4, "package_bin") in got
    assert len(r.entry_points) == 7                 # no other heuristics
    assert "pyproject.toml" in r.dependency_files
    assert "package.json" in r.dependency_files


def test_todo_hits_are_capped_at_twenty_but_count_is_full():
    body = "".join(f"# TODO item {i}\n" for i in range(1, 26)).encode()
    git = FakeGit(tree=["notes.py"], blobs={"notes.py": body})
    r = scan_facts(git, "T", now=NOW)
    assert r.todo_count == 25
    assert len(r.todo_hits) == 20


def test_no_model_imports_anywhere_in_the_new_modules():
    for mod in (facts_mod, git_mod, refcheck_mod):
        src = Path(mod.__file__).read_text(encoding="utf-8").lower()
        for bad in ("anthropic", "openai", "httpx", "requests"):
            assert bad not in src, f"{mod.__name__} mentions {bad}"


def test_subprocess_reader_on_a_real_tmp_repo(tmp_path, capsys):
    """Two human commits and one Queue: commit - commits block matches history."""
    repo = tmp_path / "DemoRepo"
    repo.mkdir()
    run_git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "main.py").write_text("# TODO: wire it\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "first human commit")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('x')\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "second human commit")
    (repo / "docs").mkdir()
    (repo / "docs" / "status.md").write_text("status\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "Queue: commit pending status write")

    git = SubprocessGitReader(repo)
    r = scan_facts(git, "DemoRepo", ref="main",
                   now=datetime.now(timezone.utc))
    head = run_git(repo, "rev-parse", "main").strip()
    assert r.head == head                            # the Queue: commit is head
    assert r.commits.human_count == 2
    assert r.commits.bookkeeping_count == 1
    assert r.commits.last_human.subject == "second human commit"
    assert r.commits.first_human.subject == "first human commit"
    assert r.commits.idle_days == 0
    assert r.commits.cadence[0] == 2
    assert r.authors == {"test": 2}
    assert (r.entry_points[0].path, r.entry_points[0].kind) == ("main.py", "file")
    assert r.todo_count == 1
    assert [m.path for m in r.most_changed] == ["main.py", "src/app.py"]
    print(r.to_json())                               # pasted into the report


def test_non_ascii_secret_path_is_skipped_via_fake_seam():
    """A path git would quote (non-ASCII) still hits the secrets/ rule."""
    live = {"src/main.py": b"# hi\n"}
    git = FakeGit(tree=["secrets/caf\u00e9.txt", "src/main.py"], blobs=live)
    r = scan_facts(git, "S", now=NOW)
    assert [s.path for s in r.skipped] == ["secrets/caf\u00e9.txt"]
    assert "secrets/caf\u00e9.txt" not in git.shown


def test_subprocess_reader_nul_paths_skip_non_ascii_secret(tmp_path):
    repo = tmp_path / "Quoted"
    repo.mkdir()
    run_git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "secrets").mkdir()
    (repo / "secrets" / "caf\u00e9.txt").write_text("key\n", encoding="utf-8")
    (repo / "main.py").write_text("print(1)\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "add files")
    git = SubprocessGitReader(repo)
    assert "secrets/caf\u00e9.txt" in git.ls_tree("main")
    logged = git.log_files("main", 5)
    assert sorted(logged[0][1]) == ["main.py", "secrets/caf\u00e9.txt"]
    r = scan_facts(git, "Quoted", ref="main", now=datetime.now(timezone.utc))
    assert [s.path for s in r.skipped] == ["secrets/caf\u00e9.txt"]
    assert all("secrets" not in m.path for m in r.most_changed)


def test_subprocess_reader_rejects_option_like_ref(tmp_path):
    git = SubprocessGitReader(tmp_path)           # no repo needed: rejects first
    for call in (lambda: git.ls_tree("--output=x"), lambda: git.log("-p"),
                 lambda: git.log_files("--all", 3),
                 lambda: git.show("-x", "a.py")):
        with pytest.raises(ValueError):
            call()


def test_git_reader_run_passes_hidden_window_flags(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        return type("R", (), {"stdout": b""})()

    monkeypatch.setattr(git_mod.subprocess, "run", fake_run)
    SubprocessGitReader(tmp_path)._run("status")
    assert seen["creationflags"] == git_mod._NO_WINDOW
