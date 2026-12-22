"""verify_cloud_audit (Verify_Cloud_Lane P2.4 + fast-track #867673):
HMAC sampling, burn-in & agreement gates, corrupt-state refusal, compare hook,
and circuit breaker.
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import verify_cloud_audit
from tests_loop.test_verify_cloud_evidence import (
    HEAD, NOW, _accept, _claim, _req, _res, _settings,
)


def test_sampled_is_keyed_deterministic_and_exact_at_bounds():
    k1 = b"a" * 32
    k2 = b"b" * 32
    assert verify_cloud_audit.sampled(k1, "AgentFlow", HEAD, "vr-1", 0.0) is False
    assert verify_cloud_audit.sampled(k1, "AgentFlow", HEAD, "vr-1", 1.0) is True
    # Deterministic per key
    first = verify_cloud_audit.sampled(k1, "AgentFlow", HEAD, "vr-1", 0.5)
    assert first == verify_cloud_audit.sampled(k1, "AgentFlow", HEAD, "vr-1", 0.5)
    # Different keys yield independent draws over a set of SHAs
    draws1 = [verify_cloud_audit.sampled(k1, "AgentFlow", f"{i:040x}", "vr-1", 0.5)
              for i in range(40)]
    draws2 = [verify_cloud_audit.sampled(k2, "AgentFlow", f"{i:040x}", "vr-1", 0.5)
              for i in range(40)]
    assert draws1 != draws2


def test_absent_audit_state_created_and_burn_in_blocks_acceptance(tmp_path):
    """When burn_in_days > 0, first use creates key + marker and refuses at rate 1.0."""
    st = _settings(tmp_path, burn_in_days=7, sample_rate=0.0)
    ledger = SimpleNamespace(records=[], read=lambda: list(ledger.records),
                             append=lambda r, m="": ledger.records.append(dict(r)))
    ok, why = _accept(tmp_path, settings=st, ledger=ledger, now=NOW)
    assert not ok and "burn-in" in why
    sd = Path(st.state_dir)
    assert (sd / verify_cloud_audit.KEY_FILE).is_file()
    assert len((sd / verify_cloud_audit.KEY_FILE).read_bytes()) == 32
    if os.name != "nt":
        assert ((sd / verify_cloud_audit.KEY_FILE).stat().st_mode & 0o777) == 0o600
    assert (sd / verify_cloud_audit.STATE_FILE).is_file()
    # Burn-in filed a Tower audit request (cloud_ok=False) once.
    assert len(ledger.records) == 1
    assert not ledger.records[0].get("cloud_ok")
    assert ledger.records[0]["requester"] == verify_cloud_audit.AUDIT_REQUESTER


def test_corrupt_audit_state_refuses_without_recreating(tmp_path):
    st = _settings(tmp_path)
    sd = Path(st.state_dir)
    sd.mkdir(parents=True)
    # Corrupt marker
    marker = sd / verify_cloud_audit.STATE_FILE
    marker.write_text("{corrupt", encoding="utf-8")
    ok, why = _accept(tmp_path, settings=st)
    assert not ok and "corrupt" in why
    assert marker.read_text(encoding="utf-8") == "{corrupt"

    # Good marker + corrupt key
    marker.write_text(json.dumps({"first_enabled_at": NOW.isoformat(),
                                  "agreements": 0, "divergences": 0}), encoding="utf-8")
    keyp = sd / verify_cloud_audit.KEY_FILE
    keyp.write_bytes(b"short")
    ok, why = _accept(tmp_path, settings=st)
    assert not ok and "corrupt" in why
    assert keyp.read_bytes() == b"short"

    # Good key + corrupt divergence log
    keyp.write_bytes(b"x" * 32)
    divp = sd / verify_cloud_audit.DIVERGENCE_FILE
    divp.write_text("not-json\n", encoding="utf-8")
    ok, why = _accept(tmp_path, settings=st)
    assert not ok and "corrupt" in why
    assert divp.read_text(encoding="utf-8") == "not-json\n"


def test_post_burn_in_agreement_gate_and_floor(tmp_path):
    st = _settings(tmp_path, burn_in_days=7, sample_rate=0.0)
    sd = Path(st.state_dir)
    sd.mkdir(parents=True)
    (sd / verify_cloud_audit.KEY_FILE).write_bytes(b"k" * 32)
    past = (NOW - timedelta(days=8)).isoformat()
    (sd / verify_cloud_audit.STATE_FILE).write_text(json.dumps({
        "first_enabled_at": past, "agreements": 19, "divergences": 0, "audited": {}
    }), encoding="utf-8")
    ok, why = _accept(tmp_path, settings=st)
    assert not ok and "19/20" in why

    # At 20 agreements, rate floors at 0.10: some SHAs pass, some sample.
    (sd / verify_cloud_audit.STATE_FILE).write_text(json.dumps({
        "first_enabled_at": past, "agreements": 20, "divergences": 0, "audited": {}
    }), encoding="utf-8")
    outcomes = [_accept(tmp_path, settings=st, req=_req(sha=f"{i:040x}"),
                        res=_res(sha=f"{i:040x}"), head=f"{i:040x}")[0]
                for i in range(30)]
    assert any(outcomes) and not all(outcomes)


def test_compare_agreement_and_divergence_trips_breaker(tmp_path):
    st = _settings(tmp_path)
    sent = []
    # Agreement increments count
    assert verify_cloud_audit.compare(
        st, _res(), {"id": "vr-t1", "repo": "AgentFlow", "sha": HEAD,
                     "outcome": "safe", "safe": True},
        mail=lambda *a: sent.append(a), now=NOW) == "agreement"
    state = json.loads((Path(st.state_dir) / verify_cloud_audit.STATE_FILE).read_text())
    assert state["agreements"] == 1 and sent == []

    # Non-verdict ignored
    assert verify_cloud_audit.compare(
        st, _res(), {"id": "vr-t2", "repo": "AgentFlow", "sha": HEAD,
                     "outcome": "queue-timeout", "safe": False},
        mail=lambda *a: sent.append(a), now=NOW) == "ignored"

    # Divergence writes verify-cloud.off and mails overseers, and accept() refuses
    sha2 = "c" * 40
    assert verify_cloud_audit.compare(
        st, _res(sha=sha2), {"id": "vr-t3", "repo": "AgentFlow", "sha": sha2,
                              "outcome": "not_safe", "safe": False,
                              "reasons": ["1 failed"]},
        mail=lambda *a: sent.append(a), now=NOW) == "divergence"
    assert (Path(st.state_dir) / verify_cloud_audit.BREAKER_FILE).is_file()
    assert sent and "divergence" in sent[0][2]
    ok, why = _accept(tmp_path, settings=st)
    assert not ok and "verify-cloud.off" in why


def test_compare_after_append_hook_and_red_post_merge_breaker(tmp_path):
    st = _settings(tmp_path)
    sent = []
    ledger = SimpleNamespace(read=lambda: [
        _req(id="vr-c"), _claim(id="vr-c"), _res(id="vr-c"),
    ])
    tower_res = {"id": "vr-t", "repo": "AgentFlow", "sha": HEAD,
                 "platform": "win32", "outcome": "safe", "safe": True}
    assert verify_cloud_audit.compare_after_append(
        st, ledger, tower_res, mail=lambda *a: sent.append(a)) == "agreement"

    # Red post-merge for non-cloud is a no-op; for ledger-cloud trips breaker
    assert verify_cloud_audit.trip_if_cloud(
        st, "ledger", repo="AgentFlow", branch="b", head=HEAD, detail="red") is False
    assert not (Path(st.state_dir) / verify_cloud_audit.BREAKER_FILE).exists()
    assert verify_cloud_audit.trip_if_cloud(
        st, "ledger-cloud", repo="AgentFlow", branch="b", head=HEAD,
        detail="red", mail=lambda *a: sent.append(a), now=NOW) is True
    assert (Path(st.state_dir) / verify_cloud_audit.BREAKER_FILE).is_file()
    assert sent and "red post-merge" in sent[-1][2]


def test_audit_request_is_never_auto_stamped_cloud_ok(tmp_path, monkeypatch):
    """The audit is the Tower's check on the cloud: `[verify.cloud] auto` must
    not turn it into a cloud-servable request."""
    from agentflow_loop import config, verify_cloud_evidence, verify_ledger
    st = _settings(tmp_path, auto=True)
    monkeypatch.setattr(config, "load", lambda *a, **k: st)
    monkeypatch.setattr(verify_cloud_evidence, "auto_stamp_eligible",
                        lambda *a, **k: True)
    recs = []
    ledger = SimpleNamespace(read=lambda: list(recs),
                             append=lambda r, m="": recs.append(dict(r)))
    rec = verify_cloud_audit.file_audit_request(ledger, _req(), _res())
    assert rec is not None and recs and not recs[0].get("cloud_ok")
    # Ordinary filings still auto-stamp by default.
    other = verify_ledger.request(ledger, "AgentFlow", f"feat/clean@{HEAD}",
                                  requester="devin-gh")
    assert other.get("cloud_ok") is True


def test_compare_after_append_ignores_malformed_cloud_counts(tmp_path):
    st = _settings(tmp_path)
    tower_res = {"id": "vr-t", "repo": "AgentFlow", "sha": HEAD,
                 "platform": "win32", "outcome": "safe", "safe": True}
    for counts in ({"passed": "many", "failed": 0, "error": 0},
                   {"passed": 5, "failed": None, "error": 0},
                   {"passed": float("inf"), "failed": 0, "error": 0},
                   {"passed": 5, "failed": [1], "error": 0},
                   ["passed"], "green"):
        ledger = SimpleNamespace(read=lambda c=counts: [
            _req(id="vr-c"), _claim(id="vr-c"), _res(id="vr-c", counts=c),
        ])
        assert verify_cloud_audit.compare_after_append(st, ledger, tower_res) is None


def test_no_secret_token_shape_in_audit_test_file():
    from agentflow_loop import merge_defer
    text = Path(__file__).read_text(encoding="utf-8")
    hits = [label for label, rx in merge_defer._SECRET_RES if rx.search(text)]
    assert hits == []
