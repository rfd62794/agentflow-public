"""config_matrix: the install-knob matrix resolver behind the status document's
`config` block (Install_Config_Consistency_Directive). Effective values with the
consumer's defaults applied, digests for secret-ish or non-scalar values, and
nothing outside the matrix ever read."""

import json
from types import SimpleNamespace

from agentflow_loop import config, config_matrix, verify, verify_lane, wip

GOOD = """
[install]
name = "test"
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


def write(tmp_path, text):
    ws, sd = tmp_path / "ws", tmp_path / "state"
    ws.mkdir(exist_ok=True)
    p = tmp_path / "agentflow.toml"
    p.write_text(text.format(ws=ws.as_posix(), sd=sd.as_posix()), encoding="utf-8")
    return p


def test_the_matrix_file_loads_and_hashes():
    matrix = config_matrix.load_matrix()
    rows = config_matrix.knobs_of(matrix)
    assert matrix.get("version") == 1
    assert len(rows) > 30
    assert all(r.get("expect") in ("same", "differs")
               and r.get("publish") in ("value", "digest") for r in rows)
    assert len(matrix) and len(config_matrix.matrix_version(matrix)) == 12
    # canonical hash: the same content hashes identically however it is ordered
    assert config_matrix.matrix_version(
        {"knobs": list(reversed(matrix["knobs"])), "version": 1}) != \
        config_matrix.matrix_version(matrix)
    assert config_matrix.matrix_version({"version": 1, "knobs": matrix["knobs"]}) == \
        config_matrix.matrix_version(matrix)


def test_a_missing_or_malformed_matrix_loads_empty(tmp_path):
    assert config_matrix.load_matrix(tmp_path / "missing.json") == {}
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    assert config_matrix.load_matrix(bad) == {}
    assert config_matrix.knobs_of({}) == []


def test_a_set_kill_knob_publishes_its_value(tmp_path):
    st = config.load(write(tmp_path, GOOD + "\n[kill]\nenabled = true\n"))
    block = config_matrix.build_block(st)
    assert block["knobs"]["kill.enabled"] is True


def test_an_unset_verify_recipe_publishes_the_resolved_default(tmp_path):
    st = config.load(write(tmp_path, GOOD))          # no [verify] at all
    block = config_matrix.build_block(st)
    assert block["knobs"]["verify.recipes.AgentFlow.timeout_s"] == \
        verify.DEFAULT_TIMEOUT_S == 1800


def test_a_set_verify_recipe_publishes_its_timeout(tmp_path):
    st = config.load(write(
        tmp_path, GOOD + "\n[verify.recipes.AgentFlow]\ntimeout_s = 5400\n"))
    block = config_matrix.build_block(st)
    assert block["knobs"]["verify.recipes.AgentFlow.timeout_s"] == 5400


def test_verify_request_timeout_resolves_like_the_consumer(tmp_path):
    st = config.load(write(tmp_path, GOOD + '\n[verify]\nrequest_timeout = "3h"\n'))
    assert config_matrix.build_block(st)["knobs"]["verify.request_timeout"] == \
        verify_lane._request_timeout_s(st) == 10800.0


def test_a_digest_knob_publishes_sha256_and_never_the_value(tmp_path):
    st = config.load(write(
        tmp_path, GOOD + '\n[mailbox]\nrelay = "claude/mailbox-secret-ref"\n'))
    block = config_matrix.build_block(st)
    published = block["knobs"]["mailbox.relay"]
    assert published.startswith("sha256:") and len(published) == len("sha256:") + 12
    assert "claude/mailbox-secret-ref" not in json.dumps(block)


def test_a_value_knob_resolving_to_a_non_scalar_falls_back_to_digest(tmp_path):
    st = config.load(write(tmp_path, GOOD + '\n[queue]\nprefer = ["A", "B"]\n'))
    published = config_matrix.build_block(st)["knobs"]["queue.prefer"]
    assert published.startswith("sha256:")


def test_secret_strings_never_appear_in_the_block(tmp_path):
    text = GOOD + (
        '\n[mailbox]\n'
        'hub_url = "http://100.64.10.1:8789"\n'
        f'token_file = "{(tmp_path / "mail.token").as_posix()}"\n'
        'relay = "claude/mailbox-secret-ref"\n')
    path = write(tmp_path, text)
    # secrets_file is an [install] key - nowhere near the matrix
    path.write_text(path.read_text(encoding="utf-8").replace(
        'state_dir = ', 'secrets_file = "C:/keep/out/secrets.env"\nstate_dir = '),
        encoding="utf-8")
    st = config.load(path)
    block = config_matrix.build_block(st)
    blob = json.dumps(block)
    for secret in ("http://100.64.10.1:8789", "mail.token",
                   "claude/mailbox-secret-ref", "secrets.env"):
        assert secret not in blob


def test_every_published_key_is_a_declared_matrix_key(tmp_path):
    st = config.load(write(tmp_path, GOOD))
    block = config_matrix.build_block(st)
    declared = {str(r["key"]) for r in config_matrix.knobs_of(config_matrix.load_matrix())}
    assert set(block["knobs"]) == declared


def test_effective_defaults_match_the_consumers(tmp_path):
    st = config.load(write(tmp_path, GOOD))
    knobs = config_matrix.build_block(st)["knobs"]
    assert knobs["queue.max_depth"] == 2           # dq_config.queue_max_depth's default
    assert knobs["dispatch.max_behind"] == 200     # dq_config.max_behind's default
    assert knobs["wip.min_review_cap"] == wip.MIN_REVIEW_CAP
    assert knobs["verify.workers"] == "auto"
    assert knobs["limits.min_free_ram_gb"] == st.limits.min_free_ram_gb
    assert knobs["kill.enabled"] is False and knobs["kill.stalled_minutes"] == 20.0


def test_limits_resolve_through_power_mode_limits(tmp_path, monkeypatch):
    from agentflow_loop import power
    boosted = SimpleNamespace(min_free_ram_gb=9.0, agent_ram_gb=4.0)
    monkeypatch.setattr(power, "mode_limits", lambda s, now=None: boosted)
    st = SimpleNamespace(limits=SimpleNamespace(min_free_ram_gb=4.0, agent_ram_gb=1.5))
    assert config_matrix.resolve_value(st, "limits.min_free_ram_gb") == 9.0


def test_an_unresolvable_key_publishes_null(tmp_path):
    matrix = {"version": 1, "knobs": [
        {"key": "nonexistent.section.key", "expect": "same", "publish": "value"}]}
    st = SimpleNamespace()
    block = config_matrix.build_block(st, matrix)
    assert block["knobs"]["nonexistent.section.key"] is None
    assert block["matrix_version"] == config_matrix.matrix_version(matrix)


def test_null_compares_as_itself_on_both_sides(tmp_path):
    st = SimpleNamespace()                          # no mailbox block at all
    assert config_matrix.resolve_value(st, "mailbox.relay") is None
