"""Sha-keyed Evidence records + typed mail: the record, its writer/reader, `kind` on the
message, and the signed verdict mail that references a record. The fake-repo fixtures are
the same shape as test_verify.py's (a local bare origin, a real git, only the suite faked)."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import evidence, mailbox, verify
from directive_queue_mcp import identity
from directive_queue_mcp import mailbox_client as mc

GREEN = "..........\n10 passed in 0.10s\n"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@e",
                           *args], check=True, capture_output=True, text=True).stdout


def commit(repo, name, text, msg):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", msg)


@pytest.fixture
def clone(tmp_path):
    origin = tmp_path / "work-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True,
                   capture_output=True)
    git(work, "checkout", "-q", "-b", "main")
    commit(work, "app.py", "x = 1\n", "init")
    # pytest.ini declares the default suite under the declared-suite gate
    # (verify_suite.suite_decision) - same fixture update as test_verify's.
    commit(work, "pytest.ini", "[pytest]\n", "declare the pytest suite")
    git(work, "push", "-q", "-u", "origin", "main")
    return work


def branch(work, name, files, base="main"):
    git(work, "checkout", "-q", "-b", name, f"origin/{base}")
    for path, text in files.items():
        commit(work, path, text, f"{name}: {path}")
    git(work, "push", "-q", "origin", name)
    git(work, "checkout", "-q", "main")


def seams(output=GREEN):
    return SimpleNamespace(git=verify._git, run=lambda command, cwd, timeout: (0, output))


@pytest.fixture
def store(tmp_path):
    return mailbox.Store(tmp_path / "state" / "mailbox.jsonl")


def _evidence(repo="AgentFlow", head="a" * 40, **over):
    fields = dict(repo=repo, branch="feature", head=head, base="b" * 40,
                  merged_tree="c" * 40,
                  suite={"passed": 10, "failed": 0, "skipped": 0,
                         "cmd": verify.DEFAULT_SUITE},
                  lint=None, scope=["packages/loop/agentflow_loop/evidence.py"],
                  at="2026-09-27T12:00:00+00:00", by="tower-b")
    return evidence.Evidence(**{**fields, **over})


def test_a_record_round_trips_through_json_keyed_by_repo_and_head(tmp_path):
    sd = tmp_path / "sd"
    ev = _evidence()
    path = evidence.write(sd, ev)
    assert path == sd / "evidence" / f"AgentFlow__{'a' * 12}.json"
    assert json.loads(path.read_text(encoding="utf-8"))["head"] == "a" * 40
    assert evidence.read("AgentFlow", "a" * 40, sd) == ev
    assert evidence.read("AgentFlow", "a" * 12, sd) == ev      # a short head reads too
    # keyed by (repo, head): same head in another repo, another head in this repo
    evidence.write(sd, _evidence(repo="Other"))
    evidence.write(sd, _evidence(head="d" * 40))
    assert evidence.read("AgentFlow", "a" * 40, sd).repo == "AgentFlow"
    assert evidence.read("Other", "a" * 40, sd).repo == "Other"
    assert evidence.read("AgentFlow", "d" * 40, sd).head == "d" * 40


def test_a_read_with_no_record_returns_none_never_raises(tmp_path):
    sd = tmp_path / "sd"
    assert evidence.read("AgentFlow", "0" * 40, sd) is None          # no dir at all
    path = evidence.path_for(sd, "AgentFlow", "0" * 40)
    path.parent.mkdir(parents=True)
    path.write_text("not json {", encoding="utf-8")
    assert evidence.read("AgentFlow", "0" * 40, sd) is None          # malformed: same answer
    path.write_text('{"repo": "AgentFlow"}', encoding="utf-8")
    assert evidence.read("AgentFlow", "0" * 40, sd) is None          # half a record: same


def test_verify_writes_one_record_for_the_exact_head(clone, tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    # evidence.default_by() reads config.load(), which falls back to the checkout's own
    # agentflow.toml when AGENTFLOW_CONFIG is unset - so `by` was whatever install the
    # suite happened to run in. Point it at a config that does not exist: no install.
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "no-install.toml"))
    branch(clone, "feature", {"lib.py": "y = 2\n", "docs/note.md": "n\n"})
    sd = tmp_path / "sd"
    rep = verify.verify(clone, "feature", seams=seams(), state_dir=sd)
    assert rep.safe and rep.evidence
    head = git(clone, "rev-parse", "origin/feature").strip()
    base = git(clone, "rev-parse", "origin/main").strip()
    ev = evidence.read("work", head, sd)
    assert ev is not None and Path(rep.evidence) == evidence.path_for(sd, "work", head)
    assert (ev.repo, ev.branch, ev.head, ev.base) == ("work", "feature", head, base)
    assert ev.merged_tree == git(clone, "merge-tree", "--write-tree", base, head).strip()
    suite = dict(ev.suite)
    seconds = suite.pop("seconds")
    assert suite == {"passed": 10, "failed": 0, "skipped": 0,
                     "cmd": verify.DEFAULT_SUITE, "workers": 1,
                     # the merge-gate evidence tier + explicit verifier; the
                     # exec tier the run used lives in run_tier (WP3)
                     "tier": "local-verify", "run_tier": "full", "verifier": "",
                     "deps_mode": "none", "smell": "none",   # starvation smell
                     "priority": "normal",     # no settings -> suite_priority is "normal"
                     "failures": [], "failures_total": 0,
                     "tail": GREEN.splitlines(), "log": rep.log}
    assert Path(suite["log"]).name == f"{rep.head}.log" and Path(suite["log"]).exists()
    assert isinstance(seconds, float) and seconds >= 0
    assert ev.lint is None and ev.scope == ["docs/note.md", "lib.py"]
    assert ev.at and ev.by == ""                       # no install configured in tests


def test_the_tier_lands_inside_the_suite_dict(clone, tmp_path, monkeypatch):
    """A scoped verify discloses its tier inside the Evidence `suite` dict -
    under `run_tier` since `tier` now names the merge-gate evidence tier
    ("local-verify", WP3); _FIELDS and the dataclass shape stay unchanged."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    sd = tmp_path / "sd"
    scoped = verify.DEFAULT_SUITE + " packages/loop/tests_loop"
    rep = verify.verify(clone, "feature", suite=scoped, tier="targeted",
                        seams=seams(), state_dir=sd)
    ev = evidence.read("work", rep.head, sd)
    assert ev is not None and ev.suite["tier"] == "local-verify"
    assert ev.suite["run_tier"] == "targeted"
    assert ev.suite["cmd"] == scoped


def test_the_record_names_the_n_the_suite_ran_with(clone, tmp_path, monkeypatch):
    """A `-n 4` suite run records workers: 4 in the Evidence suite dict - the
    telemetry key names what actually went out, not what worker_count resolved."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    sd = tmp_path / "sd"
    rep = verify.verify(clone, "feature", suite=f"{verify.DEFAULT_SUITE} -n 4",
                        seams=seams(), state_dir=sd)
    ev = evidence.read("work", rep.head, sd)
    assert ev.suite["workers"] == 4 and ev.suite["seconds"] >= 0


def test_a_record_from_before_the_telemetry_keys_still_reads(tmp_path):
    """Suite dicts written before seconds/workers existed keep parsing - the
    keys are additive."""
    sd = tmp_path / "sd"
    ev = _evidence()
    evidence.write(sd, ev)
    assert evidence.read("AgentFlow", "a" * 40, sd) == ev
    assert "seconds" not in ev.suite and "workers" not in ev.suite


def test_a_conflicted_merge_still_records_with_no_merged_tree(clone, tmp_path):
    branch(clone, "feature", {"app.py": "x = 'branch'\n"})
    commit(clone, "app.py", "x = 'main'\n", "main edits the same line")
    git(clone, "push", "-q", "origin", "main")
    sd = tmp_path / "sd"
    rep = verify.verify(clone, "feature", seams=seams(), state_dir=sd)
    assert not rep.safe
    ev = evidence.read("work", rep.head, sd)
    assert ev is not None and ev.merged_tree == ""     # no clean merge: no tree to trust
    assert ev.suite["passed"] == 0 and ev.suite["failed"] == 0
    assert "seconds" not in ev.suite and "workers" not in ev.suite  # suite never ran


def test_a_missing_branch_leaves_no_record(clone, tmp_path):
    rep = verify.verify(clone, "nope", seams=seams(), state_dir=tmp_path / "sd")
    assert not rep.safe and rep.evidence == ""         # no head sha: nothing to key on


# ---- typed mail: `kind` on the message ------------------------------------------------------

def test_kind_defaults_to_fyi_and_is_stored_on_the_message(store):
    assert store.send("a", "b", "hi")["kind"] == "fyi"
    for kind in mailbox.KINDS:
        assert store.send("a", "b", "hi", kind=kind)["kind"] == kind
    assert store.send("a", "b", "hi", kind=" Verdict ")["kind"] == "verdict"  # normalized
    with pytest.raises(mailbox.MailboxError, match="kind"):
        store.send("a", "b", "hi", kind="memo")
    # a hold's body carries the death-classifier's {cause, resume_hint, expected_resume}
    body = json.dumps({"cause": "sandbox refusal", "resume_hint": "retry on tower",
                       "expected_resume": "2026-09-28T09:00:00+00:00"})
    assert store.send("a", "b", body, kind="hold")["kind"] == "hold"


def test_kind_is_a_fifth_signed_field_and_fyi_signs_as_absent():
    base = {"at": "t", "from": "a", "to": "b", "text": "x"}
    assert identity.canonical(base) == b"t\na\nb\nx"
    assert identity.canonical({**base, "kind": "fyi"}) == identity.canonical(base)
    assert identity.canonical({**base, "kind": "FYI"}) == identity.canonical(base)
    assert identity.canonical({**base, "kind": "verdict"}) == b"t\na\nb\nx\nverdict"
    assert identity.canonical({**base, "kind": "hold"}) == b"t\na\nb\nx\nhold"


def _signing(tmp_path, name, repo, actors=()):
    """An install with both key pairs published into `repo` (test_mailbox_client's shape)."""
    state = tmp_path / f"{name}-state"
    identity.publish(identity.init(state, name), repo)
    (repo / "docs" / "identity" / f"{name}.actors").write_text(
        "\n".join([name, *actors]) + "\n", encoding="utf-8")
    cfg = tmp_path / f"{name}.toml"
    cfg.write_text(f'[install]\nname = "{name}"\nstate_dir = "{state.as_posix()}"\n')
    return {"AGENTFLOW_CONFIG": str(cfg)}


def test_a_verdict_mail_verifies_and_cannot_be_retyped(tmp_path):
    repo = tmp_path / "ids"
    env = _signing(tmp_path, "tower-b", repo, actors=["devin-tower"])
    text = '{"evidence_ref": "AgentFlow__abc123"}'
    signed = mc.signature("devin-tower", "claude-cloud", text, env=env, kind="verdict")
    assert signed["kind"] == "verdict" and set(signed) == {"at", "sig", "sigkey", "kind"}
    msg = {"id": 1, "from": "devin-tower", "to": "claude-cloud", "text": text, **signed}
    known = identity.signers(repo)
    assert identity.verdict(msg, known, repo) is True
    for tampered in ({**msg, "kind": "hold"},           # re-typed
                     {k: v for k, v in msg.items() if k != "kind"}):  # kind stripped
        assert identity.verdict(tampered, known, repo) is False
    # a signature made before `kind` existed (4 fields) still verifies once stored fyi
    plain = {"id": 2, "from": "devin-tower", "to": "claude-cloud", "text": "hi",
             **mc.signature("devin-tower", "claude-cloud", "hi", env=env)}
    assert identity.verdict(plain, known, repo) is True
    assert identity.verdict({**plain, "kind": "fyi"}, known, repo) is True


def test_the_hub_stores_kind_through_the_http_round_trip(tmp_path, store):
    import threading
    server = mailbox.serve(store, "s3cret", "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    hub = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        mid = mc.send(hub, "s3cret", "devin-tower", "claude-cloud", "ref",
                      kind="verdict")
        got = store.inbox("claude-cloud")
        assert (mid, got[0]["kind"]) == (1, "verdict")
        mc.send(hub, "s3cret", "devin-tower", "claude-cloud", "plain")
        assert store.inbox("claude-cloud")[1]["kind"] == "fyi"
    finally:
        server.shutdown()
        server.server_close()


def test_a_verdict_mail_body_resolves_to_the_record(clone, tmp_path, store):
    """The end-to-end shape: verify writes the record, a verdict mail carries its
    evidence_ref, and the reader looks the exact head up."""
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    sd = tmp_path / "sd"
    rep = verify.verify(clone, "feature", seams=seams(), state_dir=sd)
    ev = evidence.read("work", rep.head, sd)
    msg = store.send("devin-tower", "robert-claude-laptop", evidence.ref_text(ev),
                     kind="verdict")
    got = store.inbox("robert-claude-laptop")[-1]
    assert got["kind"] == "verdict" and msg["id"] == got["id"]
    found = evidence.read_ref(got["text"], sd)
    assert found == ev and found.head == rep.head
    # a moved tip has no record - the failure mode this record exists to prevent
    assert evidence.read_ref('{"evidence_ref": "work__' + "f" * 12 + '"}', sd) is None
    assert evidence.read_ref("safe to merge, honest", sd) is None


CANARY = """
[install]
name = "leak-canary"
workspace = "{ws}"
state_dir = "{sd}"
[approvers]
humans = ["robert"]
[accounts.claude]
auth_method = "claude.ai"
org_id = "org-1"
[accounts.devin]
team_id = "team-1"
"""


def test_no_test_reads_the_checkouts_own_agentflow_toml(tmp_path, monkeypatch):
    """Canary (Test_Config_Hermetic): config.load() falls back to REPO_ROOT/agentflow.toml
    when AGENTFLOW_CONFIG is unset, so a suite run in a live checkout read the developer's
    real install (`by` came back `claude-cloud`). The root conftest points the variable at
    a missing file; under that default no test may see the checkout's config."""
    from agentflow_loop import config
    root = tmp_path / "checkout"
    (tmp_path / "ws").mkdir()
    root.mkdir()
    cfg = root / "agentflow.toml"
    cfg.write_text(CANARY.format(ws=(tmp_path / "ws").as_posix(),
                                 sd=(tmp_path / "state").as_posix()), encoding="utf-8")
    assert config.load(cfg).name == "leak-canary"       # the canary itself is a valid install
    monkeypatch.setattr(config, "REPO_ROOT", root)
    monkeypatch.delenv("AGENTFLOW_AGENT", raising=False)
    assert evidence.default_by() == ""
    with pytest.raises(config.ConfigError):
        config.load()


def test_suite_is_clean_refuses_a_non_docs_suite_that_counted_nothing():
    """The PokeAgent__91a6a1e9fa2c false green: a crashed docs-tier lint_scope
    recorded 0p/0f/0s with no exit code and read clean. Outside the docs tier
    a suite that counted nothing is never evidence; the docs tier's
    lint_scope legitimately counts nothing."""
    suite = {"passed": 0, "failed": 0, "skipped": 0, "run_tier": "full"}
    assert not evidence.suite_is_clean(suite, "c" * 40)
    assert not evidence.suite_is_clean({**suite, "run_tier": "targeted"}, "c" * 40)
    # a record without run_tier predates the field and fails closed the same way
    assert not evidence.suite_is_clean(
        {k: v for k, v in suite.items() if k != "run_tier"}, "c" * 40)
    assert evidence.suite_is_clean({**suite, "run_tier": "docs"}, "c" * 40)
    assert evidence.suite_is_clean({**suite, "passed": 3}, "c" * 40)


def test_suite_is_clean_refuses_a_recorded_nonzero_exit():
    """The exit key _EXIT_KEYS already reads now actually gets written - a
    docs-tier lint_scope crash records exit != 0 and cannot pass."""
    suite = {"passed": 0, "failed": 0, "skipped": 0, "exit": 2,
             "run_tier": "docs"}
    assert not evidence.suite_is_clean(suite, "c" * 40)
    assert evidence.suite_is_clean({**suite, "exit": 0}, "c" * 40)


def test_suite_is_clean_honours_the_explicit_commands_own_skip_floor():
    """verify.py gates the 0-skipped floor on suite_exit is None: a repo's own
    check command (agentflow.check / a recipe) sets its floor through its exit
    code, so its permitted skips must not re-fail the record. RFDGameStudio's
    check.ps1 allows environmental skips (intake zips, anyCreature, npx) that
    no verify worktree can fixture away - without this gate every local
    verify record for it read not-safe (2026-11-29)."""
    suite = {"passed": 3989, "failed": 0, "skipped": 42, "run_tier": "full"}
    # no exit key: AgentFlow parsed the suite itself - the floor applies
    assert not evidence.suite_is_clean(suite, "c" * 40)
    # an explicit command's exit code is the floor it set - skips stand
    assert evidence.suite_is_clean({**suite, "exit": 0}, "c" * 40)
    # a nonzero explicit exit still fails, skips forgiven or not
    assert not evidence.suite_is_clean({**suite, "exit": 1}, "c" * 40)
    # error counts stay unconditional even beside an explicit exit
    assert not evidence.suite_is_clean({**suite, "exit": 0, "error": 1},
                                       "c" * 40)


def test_the_record_carries_the_suite_exit_code(clone, tmp_path, monkeypatch):
    """rep.suite_exit - set for the docs tier's lint_scope, a repo's own
    check and recipes - lands in the Evidence suite dict as `exit`."""
    monkeypatch.setattr(verify, "_load_settings", lambda: None)
    branch(clone, "feature", {"lib.py": "y = 2\n"})
    sd = tmp_path / "sd"
    rep = verify.verify(clone, "feature", suite="repo-own-check",
                        seams=seams(), state_dir=sd)
    ev = evidence.read("work", rep.head, sd)
    assert ev is not None and ev.suite["exit"] == 0
    assert evidence.suite_is_clean(ev.suite, ev.merged_tree)
