"""verify_result_sig: the serving install signs its ledger result; only a result signed
by the install it names verifies."""

import json
from types import SimpleNamespace

from agentflow_loop import verify_result_sig as vrs

from tests_loop.test_merge_defer import _keys

RESULT = {"type": "result", "id": "vr-1", "install": "tower", "repo": "AgentFlow",
          "sha": "a" * 40, "safe": True, "outcome": "safe", "duration_s": 12.5,
          "counts": {"passed": 3, "failed": 0}, "line": "safe-merge: verified"}


def test_sign_then_verify_round_trips_through_the_ledger_json():
    state, root = _keys()
    signed = vrs.sign(dict(RESULT), SimpleNamespace(state_dir=state))
    assert signed["sigkey"] == "tower" and signed["sig"]
    # the ledger stores one json line per record and reads it back
    back = json.loads(json.dumps(signed, sort_keys=True))
    assert vrs.verified(back, root)


def test_sign_leaves_the_record_unsigned_without_a_key(tmp_path):
    out = vrs.sign(dict(RESULT), SimpleNamespace(state_dir=tmp_path))
    assert "sig" not in out and "sigkey" not in out
    assert not vrs.verified(out, _keys()[1])


def test_sign_never_raises():
    assert vrs.sign(dict(RESULT), None) == RESULT
    assert vrs.sign(dict(RESULT, install="Not A Name"),
                    SimpleNamespace(state_dir=_keys()[0]))["install"] == "Not A Name"


def test_any_changed_field_breaks_the_signature():
    state, root = _keys()
    signed = vrs.sign(dict(RESULT), SimpleNamespace(state_dir=state))
    for field, value in (("sha", "b" * 40), ("safe", False), ("repo", "Other"),
                         ("counts", {"passed": 3, "failed": 1}), ("extra", 1)):
        assert not vrs.verified(dict(signed, **{field: value}), root), field


def test_verified_fails_closed_on_an_unreadable_directory(tmp_path):
    state, _ = _keys()
    signed = vrs.sign(dict(RESULT), SimpleNamespace(state_dir=state))
    assert not vrs.verified(signed, tmp_path / "missing")
