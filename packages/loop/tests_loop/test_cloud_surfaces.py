"""The cloud-agents surfaces: the pulse line, the overview row, the doctor
rows and `agentflow cloud status|off|on` - all over fake seams, no real state."""

import re
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import shell_overview as so
from agentflow_loop.cloud_agents import doctor_rows, lane, pulse_line
from agentflow_loop.cloud_agents.meters import Reading

NOW = datetime(2026, 10, 11, 12, 0, 0).astimezone()

ON = """
[cloud_agents]
enabled = true
dry_run = true
[cloud_agents.devin]
max_concurrent = 2
max_per_day = 10
max_quota_pct = 60
[cloud_agents.claude]
max_concurrent = 2
max_per_day = 10
max_window_pct = 60
reserve_pct = 25
mode = "routine"
"""


def _settings(tmp_path, toml=""):
    p = tmp_path / "agentflow.toml"
    p.write_text(toml, encoding="utf-8")
    return SimpleNamespace(state_dir=tmp_path / "state",
                           dispatch_logs=tmp_path / "logs",
                           source=p, name="test", protected=frozenset())


def _seams(**over):
    base = dict(now=lambda: NOW,
                kill_file_exists=lambda: False,
                rows=lambda: [],
                devin_reading=lambda: Reading(
                    True, {"daily_pct": 31, "weekly_pct": 12, "overage_usd": 0}, ""),
                claude_reading=lambda: Reading(
                    True, {"five_hour_pct": 44, "seven_day_pct": 20}, ""))
    base.update(over)
    return SimpleNamespace(**base)


def test_pulse_line_off(tmp_path):
    assert pulse_line.line(_settings(tmp_path)) == "cloud: OFF"


def test_pulse_line_enabled_shape(tmp_path):
    line = pulse_line.line(_settings(tmp_path, ON), seams=_seams())
    assert re.fullmatch(
        r"cloud: devin \d+/\d+ live, \d+ today, quota [\d?]+%/[\d?]+% "
        r"\| claude \d+/\d+, window [\d?]+% \[dry-run\]", line)


def test_pulse_line_marks_unreadable_meter(tmp_path):
    dead = Reading(False, {}, "missing")
    line = pulse_line.line(_settings(tmp_path, ON), seams=_seams(
        devin_reading=lambda: dead, claude_reading=lambda: dead))
    assert "quota ?/?" in line and "window ?" in line


def test_overview_renders_cloud_row_and_old_overview_still_renders(tmp_path):
    quiet = SimpleNamespace(pid=None, alive=False, heartbeat_age_s=None,
                            stale=False)
    old = so.Overview(supervisor=quiet, queue={}, runs={}, mail=0, power="",
                      budget=[], needs_judgment=[], digest="")
    assert "cloud" not in so.render(old)
    new = so.Overview(supervisor=quiet, queue={}, runs={}, mail=0, power="",
                      budget=[], needs_judgment=[], digest="",
                      cloud="cloud: OFF")
    assert "cloud: OFF" in so.render(new)
    no_source = SimpleNamespace(
        supervisor=lambda: quiet, queue=lambda: {}, runs=lambda: {},
        mail=lambda: 0, power=lambda: "", budget=lambda: [],
        needs_judgment=lambda: [], digest=lambda: "")
    text = so.render(so.collect(_settings(tmp_path), sources=no_source))
    assert "cloud" not in text
    with_cloud = SimpleNamespace(**{**vars(no_source),
                                    "cloud": lambda: "cloud: OFF"})
    text = so.render(so.collect(_settings(tmp_path), sources=with_cloud))
    assert "cloud: OFF" in text


def test_doctor_rows_off_and_enabled_findings(tmp_path):
    assert doctor_rows.rows(_settings(tmp_path)) == [
        (True, "cloud agents: off ([cloud_agents] enabled = false)")]
    # enabled, devin's concurrency cap left at 0, both meters unreadable
    s = _settings(tmp_path, ON.replace("max_concurrent = 2",
                                       "max_concurrent = 0", 1))
    seams = _seams(devin_reading=lambda: Reading(False, {}, "file missing"),
                   claude_reading=lambda: Reading(False, {}, "picture down"))
    out = doctor_rows.rows(s, seams=seams)
    assert out[0][0] is True and "cloud agents: on" in out[0][1]
    assert "dry_run=true" in out[0][1] and "kill file absent" in out[0][1]
    assert (False, "cloud agents: devin max_concurrent is 0 while enabled") in out
    assert any(not ok and "devin meter unreadable" in msg for ok, msg in out)
    assert any(not ok and "claude meter unreadable" in msg for ok, msg in out)


def test_doctor_rows_peer_window_and_last_session(tmp_path):
    """WP4 of the Tower cloud-Claude integration: with a cloud_peer carrying
    merge = false, doctor reports the peer and the flag, the claude window
    when the meter reads, and the newest cloud session's age."""
    s = _settings(tmp_path, ON)
    s.collective = {"cloud_peer": {"install": "claude-cloud-tower",
                                   "hostname": "cloud-claude-tower",
                                   "merge": False}}
    runs = [{"where": "cloud-claude", "provider_session_id": "s1",
             "started": (NOW - timedelta(hours=30)).isoformat()}]
    out = doctor_rows.rows(s, seams=_seams(rows=lambda: runs))
    assert (True, "cloud agents: cloud peer cloud-claude-tower seen, "
                  "merges off") in out
    assert any(ok and "claude window 5h 44% / 7d 20%" in msg for ok, msg in out)
    assert any(ok and "last claude session 1d ago" in msg for ok, msg in out)


def test_doctor_rows_flag_a_non_boolean_merge_by_name(tmp_path):
    """merge = "false" (a string) fails closed in cloud-watch; doctor says so, naming
    the key and the bad value, and still matches a claude-cloud-tower peers entry."""
    s = _settings(tmp_path, ON)
    s.collective = {"peers": [{"install": "claude-cloud-tower",
                               "hostname": "cloud-claude-tower", "merge": "false"}]}
    out = doctor_rows.rows(s, seams=_seams())
    assert (False, "cloud agents: cloud peer cloud-claude-tower: merge = 'false' is not a "
                   "boolean (use true or false); treated as merges off") in out
    s.collective["peers"][0]["merge"] = True
    out = doctor_rows.rows(s, seams=_seams())
    assert (True, "cloud agents: cloud peer cloud-claude-tower seen") in out


def test_doctor_rows_missing_peer_flags_only_with_claude_on(tmp_path):
    """No peer at all: a finding while the claude lane is configured, a quiet
    ok-row for a devin-only install."""
    out = doctor_rows.rows(_settings(tmp_path, ON), seams=_seams())
    assert any(not ok and "cloud_peer" in msg for ok, msg in out)
    assert any(ok and "no claude cloud sessions yet" in msg for ok, msg in out)
    devin_only = ON.replace('[cloud_agents.claude]\nmax_concurrent = 2\n'
                            'max_per_day = 10\nmax_window_pct = 60\n'
                            'reserve_pct = 25\nmode = "routine"\n', "")
    out = doctor_rows.rows(_settings(tmp_path, devin_only), seams=_seams())
    assert (True, "cloud agents: no cloud peer configured") in out


def test_cloud_cli_off_on_idempotent(tmp_path, monkeypatch, capsys):
    from agentflow_loop.cli_commands import cloud
    monkeypatch.setattr("agentflow_loop.cli_commands._shared.load_settings",
                        lambda: _settings(tmp_path, ON))
    kill = tmp_path / "state" / "cloud-agents.off"
    args = SimpleNamespace(cloud_cmd="off")
    assert cloud.dispatch(args) == 0 and kill.is_file()
    assert cloud.dispatch(args) == 0 and kill.is_file()    # idempotent
    assert cloud.dispatch(SimpleNamespace(cloud_cmd="on")) == 0
    assert not kill.exists()
    assert cloud.dispatch(SimpleNamespace(cloud_cmd="on")) == 0  # idempotent


def test_cloud_cli_status_prints_verdict(tmp_path, monkeypatch, capsys):
    from agentflow_loop.cli_commands import cloud
    monkeypatch.setattr("agentflow_loop.cli_commands._shared.load_settings",
                        lambda: _settings(tmp_path, ON))
    monkeypatch.setattr(lane, "default_seams", lambda _s: _seams())
    assert cloud.dispatch(SimpleNamespace(cloud_cmd="status")) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("cloud:")
    assert "devin: allow" in out and "claude: allow" in out


# --- Devin v3 key/org/probe doctor rows (WP0/WP5) -----------------------------

_KEY = "cog_DOCTORKEY9"
_ORG = "org-DOCTORORG123"


class _Probe:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, *, headers, body, timeout):
        from agentflow_loop.cloud_agents.http import Response
        self.calls.append((method, url))
        r = self.responses.pop(0)
        return r if isinstance(r, Response) else Response(200, r, None)


def _keyed(tmp_path, secrets_text, toml=ON):
    secrets = tmp_path / "secrets.env"
    secrets.write_text(secrets_text, encoding="utf-8")
    s = _settings(tmp_path, toml)
    s.secrets_file = secrets
    return s


def _devin_rows(out):
    return [(ok, msg) for ok, msg in out if "devin DEVIN_" in msg
            or "/v3/self" in msg or "session list" in msg or "org id" in msg]


def test_doctor_rows_flag_missing_key_and_org_without_any_call(tmp_path):
    client = _Probe()
    s = _keyed(tmp_path, "OTHER=x\n")
    out = _devin_rows(doctor_rows.rows(s, seams=_seams(), client=client))
    assert (False, "cloud agents: devin DEVIN_API_KEY missing from the key/secrets file") in out
    assert (False, "cloud agents: devin DEVIN_ORG_ID missing from the key/secrets file") in out
    assert client.calls == []


def test_doctor_rows_probe_ok_prints_no_key_or_org_id(tmp_path):
    client = _Probe({"principal_type": "service_user", "service_user_name": "AgentFlow",
                     "org_id": _ORG},
                    {"items": [], "end_cursor": None, "has_next_page": False,
                     "total": 0})
    s = _keyed(tmp_path, f"DEVIN_API_KEY={_KEY}\nDEVIN_ORG_ID={_ORG}\n")
    out = doctor_rows.rows(s, seams=_seams(), client=client)
    text = "\n".join(m for _ok, m in out)
    assert (True, "cloud agents: devin /v3/self ok (service_user AgentFlow)") in out
    assert (True, "cloud agents: devin session list permission ok (0 sessions)") in out
    assert _KEY not in text and _ORG not in text
    assert [c[0] for c in client.calls] == ["GET", "GET"]
    assert client.calls[0][1].endswith("/v3/self")
    assert client.calls[1][1].endswith("/sessions?first=1")


def test_doctor_rows_org_mismatch_key_invalid_and_transport_failure(tmp_path):
    from agentflow_loop.cloud_agents.http import Response
    s = _keyed(tmp_path, f"DEVIN_API_KEY={_KEY}\nDEVIN_ORG_ID={_ORG}\n")
    mismatch = _Probe({"principal_type": "service_user", "org_id": "org-ELSEWHERE9"},
                      {"items": [], "has_next_page": False})
    out = doctor_rows.rows(s, seams=_seams(), client=mismatch)
    assert any(not ok and "does not match" in msg for ok, msg in out)
    invalid = _Probe(Response(401, {"title": "Unauthorized", "detail":
                                    f"bad {_KEY} for {_ORG}"}, "HTTP 401"))
    out = doctor_rows.rows(s, seams=_seams(), client=invalid)
    text = "\n".join(m for _ok, m in out)
    assert any(not ok and "/v3/self failed (HTTP 401)" in msg for ok, msg in out)
    assert _KEY not in text and _ORG not in text
    down = _Probe(Response(0, None, f"connection refused to {_ORG}"))
    out = doctor_rows.rows(s, seams=_seams(), client=down)
    text = "\n".join(m for _ok, m in out)
    assert any(not ok and "/v3/self failed (HTTP 0)" in msg for ok, msg in out)
    assert _ORG not in text


def test_doctor_rows_list_permission_failure_is_a_failing_row(tmp_path):
    from agentflow_loop.cloud_agents.http import Response
    s = _keyed(tmp_path, f"DEVIN_API_KEY={_KEY}\nDEVIN_ORG_ID={_ORG}\n")
    client = _Probe({"principal_type": "service_user", "org_id": _ORG},
                    Response(403, {"detail": f"no ViewOrgSessions for {_ORG}"}, "HTTP 403"))
    out = doctor_rows.rows(s, seams=_seams(), client=client)
    text = "\n".join(m for _ok, m in out)
    assert any(not ok and "session list failed (HTTP 403)" in msg for ok, msg in out)
    assert _ORG not in text and _KEY not in text


def test_doctor_rows_off_makes_no_probe(tmp_path):
    client = _Probe()
    s = _keyed(tmp_path, f"DEVIN_API_KEY={_KEY}\nDEVIN_ORG_ID={_ORG}\n", toml="")
    assert len(doctor_rows.rows(s, client=client)) == 1
    assert client.calls == []
