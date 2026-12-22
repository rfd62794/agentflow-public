"""verify_intoto: a stored verify report as a DSSE-signed in-toto test-result Statement.

OSS_InToto_Test_Result_Attestation_Directive (trial, opt-in). Keys come from
identity.init in tmp_path; no network, no external tool.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import verify_intoto, verify_reports

SHA = "a" * 40
BASE = "b" * 40
INSTALL = "testbox"


def _rep(**kw):
    """A finished verify() Report shape run_payload reads."""
    base = dict(head=SHA, base=BASE, safe=True, line="suite -> 10 passed",
                reasons=[], conflicts=[], counts={"passed": 10, "failed": 0, "skipped": 0},
                new_failures=[], integrity=[])
    base.update(kw)
    return SimpleNamespace(**base)


# Every outcome the lane writes, as run_payload builds it (plus the deleted-branch
# verdict shape): name -> (payload, expected result or None for "no statement").
def _cases():
    rp = verify_reports.run_payload
    return {
        "safe": (rp("AgentFlow", "feat/x", _rep(), declared_class="code",
                    effective_tier="full"), "PASSED"),
        "safe-skips": (rp("AgentFlow", "feat/x", _rep(
            counts={"passed": 9, "failed": 0, "skipped": 2}, skip_reason="docs only"),
            tier="targeted"), "WARNED"),
        "not_safe": (rp("AgentFlow", "feat/x", _rep(
            safe=False, counts={"passed": 8, "failed": 2, "skipped": 0},
            new_failures=["tests/test_a.py::test_one", "tests/test_b.py::test_two"])),
            "FAILED"),
        "conflict": (rp("AgentFlow", "feat/x", _rep(safe=False, conflicts=["a.py"])), None),
        "queue-timeout": (rp("AgentFlow", "feat/x", _rep(safe=False, queue_timeout=True)),
                          None),
        "resource-kill": (rp("AgentFlow", "feat/x", _rep(safe=False, resource_kill=True)),
                          None),
        "verify-error": (rp("AgentFlow", "feat/x", _rep(safe=False, verify_error="boom")),
                         None),
        "inconclusive": (rp("AgentFlow", "feat/x", _rep(safe=False, timed_out=True)), None),
        "already_merged": ({"repo": "AgentFlow", "branch": "feat/x", "sha": SHA,
                            "outcome": "already_merged", "safe": False, "counts": {},
                            "new_failures": [], "tier": "merge-evidence"}, None),
    }


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A state dir with this install's keys, the key directory published under a
    repo root, and an AGENTFLOW_CONFIG turning the trial on."""
    from directive_queue_mcp import identity
    state, root = tmp_path / "state", tmp_path / "repo"
    identity.publish(identity.init(state, INSTALL), root)
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(f'[install]\nname = "{INSTALL}"\nstate_dir = "{state.as_posix()}"\n'
                   "[verify]\nintoto_statements = true\n", encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    monkeypatch.setattr(verify_intoto, "_noted", set())
    return SimpleNamespace(state=state, root=root, cfg=cfg, env={"AGENTFLOW_CONFIG": str(cfg)})


def _decoded(path: Path) -> dict:
    env = json.loads(path.read_text(encoding="utf-8"))
    return json.loads(base64.b64decode(env["payload"]))


# ---- mapping -------------------------------------------------------------------------------

@pytest.mark.parametrize("name", list(_cases()))
def test_each_outcome_maps_or_writes_nothing(install, name):
    payload, expected = _cases()[name]
    verify_reports.save_report(install.state, "AgentFlow", "feat/x", SHA, payload)
    path = verify_intoto.statement_path(install.state, "AgentFlow", "feat/x", SHA)
    assert verify_reports.report_path(install.state, "AgentFlow", "feat/x", SHA).is_file()
    if expected is None:
        assert not path.exists()
        return
    stmt = _decoded(path)
    assert stmt["_type"] == "https://in-toto.io/Statement/v1"
    assert stmt["predicateType"] == "https://in-toto.io/attestation/test-result/v0.1"
    assert stmt["subject"] == [{"name": "AgentFlow@feat/x", "digest": {"gitCommit": SHA}}]
    pred = stmt["predicate"]
    assert pred["result"] == expected
    assert pred["passedTests"] == [] and pred["warnedTests"] == []
    assert pred["failedTests"] == list(payload["new_failures"])
    config = {d["name"]: d for d in pred["configuration"]}
    assert config["merge-base"]["digest"] == {"gitCommit": BASE}
    tier = config["tier"]
    assert base64.b64decode(tier["content"]).decode() == payload["tier"]
    assert tier["annotations"]["counts"] == payload["counts"]
    assert ("skip_reason" in tier["annotations"]) == bool(payload.get("skip_reason"))
    assert base64.b64decode(config["effective_tier"]["content"]).decode() \
        == payload["effective_tier"]
    assert verify_intoto.check(path, install.root)


def test_declared_class_descriptor_and_stale_head():
    payload, _ = _cases()["safe"]
    stmt = verify_intoto.statement("AgentFlow", "feat/x", SHA, payload)
    names = [d["name"] for d in stmt["predicate"]["configuration"]]
    assert names == ["merge-base", "tier", "effective_tier", "declared_class"]
    # an --allow-stale-head run is never current-head evidence; a bad sha has no subject
    assert verify_intoto.statement("AgentFlow", "b", SHA, dict(payload, head_mismatch=True)) \
        is None
    assert verify_intoto.statement("AgentFlow", "b", "not-a-sha", payload) is None


# ---- DSSE ----------------------------------------------------------------------------------

def test_pae_matches_the_dsse_spec_example():
    # DSSE protocol.md: PAE("http://example.com/HelloWorld", "hello world")
    assert verify_intoto.pae("http://example.com/HelloWorld", b"hello world") \
        == b"DSSEv1 29 http://example.com/HelloWorld 11 hello world"
    # lengths are byte counts, not character counts
    assert verify_intoto.pae("t", "é".encode()) == b"DSSEv1 1 t 2 " + "é".encode()


def test_envelope_shape_and_keyid(install):
    from directive_queue_mcp import identity
    payload, _ = _cases()["safe"]
    path = verify_intoto.maybe_write(install.state, "AgentFlow", "feat/x", SHA, payload,
                                     env=install.env)
    env = json.loads(path.read_text(encoding="utf-8"))
    assert set(env) == {"payloadType", "payload", "signatures"}
    assert env["payloadType"] == "application/vnd.in-toto+json"
    raw_pub, _ = identity.load_sign_public(identity.paths(install.state, INSTALL).sign_pub)
    assert env["signatures"][0]["keyid"] == identity.fingerprint(raw_pub)
    body = base64.b64decode(env["payload"])
    assert identity.verify(verify_intoto.pae(env["payloadType"], body),
                           env["signatures"][0]["sig"], raw_pub)
    assert path.name == f"feat_x@{SHA}.intoto.json"
    assert not list(path.parent.glob("*.tmp"))


def test_tampered_payload_fails_check(install):
    payload, _ = _cases()["not_safe"]
    path = verify_intoto.maybe_write(install.state, "AgentFlow", "feat/x", SHA, payload,
                                     env=install.env)
    env = json.loads(path.read_text(encoding="utf-8"))
    stmt = json.loads(base64.b64decode(env["payload"]))
    stmt["predicate"]["result"] = "PASSED"
    env["payload"] = base64.b64encode(json.dumps(stmt).encode()).decode()
    path.write_text(json.dumps(env), encoding="utf-8")
    assert not verify_intoto.check(path, install.root)


def test_revoked_key_fails_check(install):
    from directive_queue_mcp import revocation
    payload, _ = _cases()["safe"]
    path = verify_intoto.maybe_write(install.state, "AgentFlow", "feat/x", SHA, payload,
                                     env=install.env)
    assert verify_intoto.check(path, install.root)
    assert verify_intoto.check(path, install.root, install=INSTALL)
    assert not verify_intoto.check(path, install.root, install="someone-else")
    revocation.revoke(install.root, INSTALL, reason="test: key lost")
    assert not verify_intoto.check(path, install.root)


def test_check_never_raises_on_junk(tmp_path, install):
    junk = tmp_path / "junk.intoto.json"
    for text in ("", "not json", "[]", '{"payloadType": "x"}',
                 '{"payloadType": "application/vnd.in-toto+json", "payload": "!!"}'):
        junk.write_text(text, encoding="utf-8")
        assert not verify_intoto.check(junk, install.root)
    assert not verify_intoto.check(tmp_path / "missing.json", install.root)


# ---- off, no key, failure ------------------------------------------------------------------

def test_key_off_writes_no_file(install):
    install.cfg.write_text(install.cfg.read_text().replace("true", "false"), encoding="utf-8")
    payload, _ = _cases()["safe"]
    verify_reports.save_report(install.state, "AgentFlow", "feat/x", SHA, payload)
    assert not list(install.state.rglob("*.intoto.json"))
    install.cfg.write_text(install.cfg.read_text().replace(
        "intoto_statements = false\n", ""), encoding="utf-8")       # absent = off
    verify_reports.save_report(install.state, "AgentFlow", "feat/x", SHA, payload)
    assert not list(install.state.rglob("*.intoto.json"))
    assert verify_intoto.settings_of({}) == (False, "")             # no config at all


def test_no_key_writes_nothing_and_notes_once(tmp_path, install, caplog):
    other = tmp_path / "keyless"
    payload, _ = _cases()["safe"]
    with caplog.at_level("WARNING", logger="agentflow_loop.verify_intoto"):
        for _ in range(3):
            assert verify_intoto.maybe_write(other, "AgentFlow", "feat/x", SHA, payload,
                                             env=install.env) is None
    assert not list(other.rglob("*.intoto.json"))
    assert not (other / "identity").exists()                       # never generates a key
    notes = [r for r in caplog.records if "agentflow identity init" in r.getMessage()]
    assert len(notes) == 1


def test_signing_error_leaves_the_report_intact(install, monkeypatch, caplog):
    from directive_queue_mcp import identity

    def boom(data, key):
        raise identity.IdentityError("cannot sign")

    monkeypatch.setattr(identity, "sign", boom)
    payload, _ = _cases()["safe"]
    with caplog.at_level("WARNING", logger="agentflow_loop.verify_intoto"):
        verify_reports.save_report(install.state, "AgentFlow", "feat/x", SHA, payload)
        verify_reports.save_report(install.state, "AgentFlow", "feat/x", SHA, payload)
    assert verify_reports.stored_report(install.state, "AgentFlow", "feat/x", SHA) == payload
    assert not list(install.state.rglob("*.intoto.json*"))
    assert len([r for r in caplog.records if "cannot sign" in r.getMessage()]) == 1


def test_save_run_outcome_unchanged_when_statement_fails(install, monkeypatch):
    monkeypatch.setattr(verify_intoto, "write",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    out = verify_reports.save_run(install.state, "AgentFlow", "feat/x", _rep())
    assert out == str(verify_reports.report_path(install.state, "AgentFlow", "feat/x", SHA))
    assert verify_reports.stored_report(install.state, "AgentFlow", "feat/x", SHA)["safe"]



def test_main_red_does_not_read_the_signed_statement_as_a_report(tmp_path):
    from agentflow_loop import main_red
    stmt = verify_intoto.statement_path(tmp_path, "o/r", "main", "a" * 40)
    stmt.parent.mkdir(parents=True)
    # an envelope with a far-future `at`: picked up as a report it would win _newer
    stmt.write_text(json.dumps({"payloadType": "x", "at": "2099-01-01T00:00:00+00:00",
                                "sha": "a" * 40}))
    assert main_red.record_for(tmp_path, "o/r", "main") is None


def test_a_later_save_with_no_statement_removes_the_stale_one(tmp_path, monkeypatch):
    path = verify_intoto.statement_path(tmp_path, "o/r", "main", "b" * 40)
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    monkeypatch.setattr(verify_intoto, "statement", lambda *a, **k: None)
    assert verify_intoto.write(tmp_path, "o/r", "main", "b" * 40, {}, "lap") is None
    assert not path.exists()
