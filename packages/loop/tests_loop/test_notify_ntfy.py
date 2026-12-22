"""[notify.ntfy]: the opt-in phone push teed after the install's notifier.

No test touches the network: every POST goes to a fake opener that records the
urllib Request it was handed."""

import io
import json
import urllib.error
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from agentflow_loop import notify_ntfy, plugins
from agentflow_loop.cli_commands import notify_replay as replay_cli
from agentflow_loop.messages import Message
from agentflow_loop.notify import FileNotifier

TOPIC = "https://ntfy.example/test-topic-0123456789"
DAY = datetime(2026, 12, 1, 12, 0)          # inside notify_ok hours
NIGHT = datetime(2026, 12, 1, 23, 30)       # outside


class FakeOpener:
    def __init__(self, status=200, raises=None):
        self.requests = []
        self.status = status
        self.raises = raises

    def __call__(self, request, timeout=None):
        self.requests.append((request, timeout))
        if self.raises is not None:
            raise self.raises
        return _Resp(self.status)


class _Resp:
    def __init__(self, status):
        self.status = status

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _settings(tmp_path, ntfy=None, secrets=None):
    s = SimpleNamespace(state_dir=tmp_path / "state", name="test",
                        notifier="agentflow_loop.notify:FileNotifier",
                        plugin_paths=(), secrets_file=secrets,
                        notify={"ntfy": ntfy} if ntfy is not None else {})
    s.digest = s.state_dir / "digest.md"
    return s


def _on(**kw):
    return {"enabled": True, "topic_url": TOPIC, **kw}


def _headers(req):
    return {k.lower(): v for k, v in req.header_items()}


# --- disabled = unchanged -------------------------------------------------------


def test_disabled_returns_the_very_same_notifier(tmp_path):
    for ntfy in (None, {}, {"enabled": False, "topic_url": TOPIC},
                 {"enabled": True, "topic_url": ""}):
        s = _settings(tmp_path, ntfy)
        inner = FileNotifier(s)
        assert notify_ntfy.wrap(inner, s) is inner
        built = plugins.build_notifier(s)
        assert type(built) is FileNotifier


def test_disabled_digest_bytes_match_and_no_post(tmp_path):
    """The digest file written through the build path is byte-identical with
    ntfy off, and with ntfy on (the tee runs the same FileNotifier first)."""
    plain_s = _settings(tmp_path / "a")
    tee_s = _settings(tmp_path / "b", _on())
    opener = FakeOpener()
    plain = plugins.build_notifier(plain_s)
    tee = notify_ntfy.wrap(FileNotifier(tee_s), tee_s, opener=opener)
    assert isinstance(tee, notify_ntfy.NtfyTee)
    msg = Message(sender="test", category="alert", what="row went Blocked",
                  affects="Repo/X_Directive.md")
    for n in (plain, tee):
        assert n.notify("hello  world", now=DAY) == "sent"
        assert n.notify("x", urgent=True, message=msg, now=DAY) == "sent"
    assert plain_s.digest.read_bytes() == tee_s.digest.read_bytes()
    assert len(opener.requests) == 1          # only the urgent one matched send


def test_off_post_is_a_noop():
    opener = FakeOpener()
    assert notify_ntfy.post(notify_ntfy.NtfyConfig(), "t", "b", opener=opener) == "ntfy: off"
    assert opener.requests == []


# --- transport --------------------------------------------------------------------


def test_post_shape_headers_and_cap(tmp_path):
    cfg = notify_ntfy.load_cfg(_settings(tmp_path, _on()))
    opener = FakeOpener()
    body = "é" * 3000                                      # 6000 bytes
    assert notify_ntfy.post(cfg, "Title\nline", body, priority=5, tags=("warning",),
                            opener=opener) == "sent"
    req, timeout = opener.requests[0]
    assert req.full_url == TOPIC and req.get_method() == "POST" and timeout == 10.0
    h = _headers(req)
    assert h["title"] == "Title line" and h["priority"] == "5" and h["tags"] == "warning"
    assert "authorization" not in h
    assert len(req.data) <= notify_ntfy.BODY_CAP
    req.data.decode("utf-8")                                   # never split a character


def test_bearer_only_when_secret_has_a_value(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("NTFY_TOKEN=tk_abcdefghijklmnopqrstuvwx\nEMPTY=\n", encoding="utf-8")
    opener = FakeOpener()
    for name, expect in (("NTFY_TOKEN", "Bearer tk_abcdefghijklmnopqrstuvwx"),
                         ("EMPTY", None), ("MISSING", None)):
        cfg = notify_ntfy.load_cfg(_settings(tmp_path, _on(token_secret=name), secrets))
        notify_ntfy.post(cfg, "t", "b", opener=opener)
        assert _headers(opener.requests[-1][0]).get("authorization") == expect


def test_network_errors_are_strings_without_url_or_token(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("NTFY_TOKEN=tk_abcdefghijklmnopqrstuvwx\n", encoding="utf-8")
    cfg = notify_ntfy.load_cfg(_settings(tmp_path, _on(token_secret="NTFY_TOKEN"), secrets))
    errors = [urllib.error.URLError(f"cannot reach {TOPIC}"),
              urllib.error.HTTPError(TOPIC, 403, "Forbidden", {}, io.BytesIO()),
              TimeoutError(TOPIC), OSError("boom")]
    for exc in errors:
        out = notify_ntfy.post(cfg, "t", "b", opener=FakeOpener(raises=exc))
        assert out.startswith("ntfy failed")
        assert "ntfy.example" not in out and "test-topic" not in out and "tk_" not in out
    assert notify_ntfy.post(cfg, "t", "b", opener=FakeOpener(status=500)) == "ntfy failed: HTTP 500"


def test_a_failing_push_never_fails_the_notifier(tmp_path):
    s = _settings(tmp_path, _on())
    tee = notify_ntfy.wrap(FileNotifier(s), s, opener=FakeOpener(raises=RuntimeError("x")))
    assert tee.notify("needs-robert: decide", urgent=True, now=DAY) == "sent"
    assert tee.last_push == "ntfy failed: RuntimeError"


# --- scrub and no leaks -----------------------------------------------------------


def test_every_body_and_title_is_scrubbed(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("X=1\n", encoding="utf-8")
    s = _settings(tmp_path, _on(), secrets)
    opener = FakeOpener()
    tee = notify_ntfy.wrap(FileNotifier(s), s, opener=opener)
    leak = "ghp_" + "a" * 36
    tee.notify(f"Blocked: token={leak} from {secrets}", now=DAY)
    req = opener.requests[0][0]
    sent = req.data.decode("utf-8") + _headers(req)["title"]
    assert leak not in sent and str(secrets) not in sent and "secrets.env" not in sent


def test_no_url_topic_or_token_in_state_or_digest(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("NTFY_TOKEN=tk_abcdefghijklmnopqrstuvwx\n", encoding="utf-8")
    s = _settings(tmp_path, _on(token_secret="NTFY_TOKEN"), secrets)
    tee = notify_ntfy.wrap(FileNotifier(s), s, opener=FakeOpener(raises=urllib.error.URLError(TOPIC)))
    for i in range(10):
        tee.notify(f"Blocked row {i}", urgent=i % 2 == 0, now=DAY)
    for path in s.state_dir.iterdir():
        text = path.read_text(encoding="utf-8")
        assert "ntfy.example" not in text and "test-topic" not in text and "tk_" not in text


# --- filter, quiet hours, hourly fold ---------------------------------------------


def test_send_list_filters_kinds(tmp_path):
    s = _settings(tmp_path, _on(send=["urgent"]))
    opener = FakeOpener()
    tee = notify_ntfy.wrap(FileNotifier(s), s, opener=opener)
    tee.notify("plain fyi", now=DAY)
    tee.notify("Repo/A_Directive.md is Blocked", now=DAY)
    assert opener.requests == []
    tee.notify("disk full", urgent=True, now=DAY)
    assert len(opener.requests) == 1
    assert _headers(opener.requests[0][0])["priority"] == "5"


def test_blocked_kind_and_structured_message(tmp_path):
    s = _settings(tmp_path, _on())
    opener = FakeOpener()
    tee = notify_ntfy.wrap(FileNotifier(s), s, opener=opener)
    tee.notify("x", message=Message(sender="test", category="action",
                                    what="needs-robert: merge decision"), now=DAY)
    tee.notify("plain fyi", message=Message(sender="test", category="fyi", what="ok"), now=DAY)
    assert len(opener.requests) == 1
    h = _headers(opener.requests[0][0])
    assert h["priority"] == "3" and h["title"] == "test: needs-robert: merge decision"


def test_quiet_hours_only_urgent(tmp_path):
    s = _settings(tmp_path, _on())
    opener = FakeOpener()
    tee = notify_ntfy.wrap(FileNotifier(s), s, opener=opener)
    tee.notify("A is Blocked", now=NIGHT)
    assert opener.requests == [] and tee.last_push == "ntfy: held (quiet)"
    tee.notify("B is Blocked", urgent=True, now=NIGHT)
    assert len(opener.requests) == 1
    assert "+1 more in the digest" in opener.requests[0][0].data.decode()
    off = _settings(tmp_path / "q", _on(quiet_hours=False))
    opener2 = FakeOpener()
    notify_ntfy.wrap(FileNotifier(off), off, opener=opener2).notify("A is Blocked", now=NIGHT)
    assert len(opener2.requests) == 1


def test_hourly_fold(tmp_path):
    s = _settings(tmp_path, _on(max_per_hour=2))
    opener = FakeOpener()
    tee = notify_ntfy.wrap(FileNotifier(s), s, opener=opener)
    for minute in range(5):
        tee.notify(f"row {minute} Blocked", now=DAY.replace(minute=minute))
    assert len(opener.requests) == 2 and tee.last_push == "ntfy: held (rate)"
    tee.notify("row 9 Blocked", now=DAY.replace(hour=13, minute=1))   # window freed
    assert len(opener.requests) == 3
    assert opener.requests[-1][0].data.decode().endswith("(+3 more in the digest)")
    state = json.loads((s.state_dir / notify_ntfy.STATE_NAME).read_text(encoding="utf-8"))
    assert state["folded"] == 0


# --- digest push ------------------------------------------------------------------


def test_push_digest_needs_digest_in_send_and_skips_nothing_new(tmp_path):
    opener = FakeOpener()
    s = _settings(tmp_path, _on())
    assert notify_ntfy.push_digest(s, "beat-digest", ["a"], opener=opener, now=DAY) \
        == "ntfy: digest not in send"
    s = _settings(tmp_path, _on(send=["digest"]))
    assert notify_ntfy.push_digest(s, "beat-digest", ["NOTHING NEW"], opener=opener) \
        == "ntfy: nothing new"
    assert notify_ntfy.push_digest(s, "beat-digest", [], opener=opener) == "ntfy: nothing new"
    assert opener.requests == []
    assert notify_ntfy.push_digest(s, "beat-digest", ["PR #1 opened", "mail 3"],
                                   opener=opener, now=DAY) == "sent"
    req = opener.requests[0][0]
    assert req.data.decode() == "PR #1 opened\nmail 3"
    assert _headers(req)["title"] == "test: beat-digest (2)"


def test_beat_digest_main_ntfy_flag(tmp_path, monkeypatch, capsys):
    from agentflow_loop import beat_digest
    s = _settings(tmp_path, _on(send=["digest"]))
    opener = FakeOpener()
    monkeypatch.setattr(notify_ntfy.st, "notify_ok", lambda now: True)
    results = iter([{"lines": ["NOTHING NEW"], "nothing_new": True},
                    {"lines": ["PR #2 pushed"], "nothing_new": False}])
    monkeypatch.setattr(beat_digest, "digest", lambda *a, **k: next(results))
    assert beat_digest.main(s, ntfy=True, opener=opener) == 0
    assert opener.requests == []
    assert beat_digest.main(s, ntfy=True, opener=opener) == 0
    out = capsys.readouterr()
    assert out.out.splitlines() == ["NOTHING NEW", "PR #2 pushed"]     # stdout unchanged
    assert "ntfy: sent" in out.err and len(opener.requests) == 1


def test_orchestrator_digest_main_pushes_attention_only(tmp_path, monkeypatch, capsys):
    from agentflow_loop import orchestrator_digest
    s = _settings(tmp_path, _on(send=["digest"]))
    opener = FakeOpener()
    monkeypatch.setattr(notify_ntfy.st, "notify_ok", lambda now: True)
    monkeypatch.setattr(orchestrator_digest, "digest", lambda *a, **k: {
        "lines": ["## Devices", "x", "## Attention", "- dead run Y"],
        "model": {}, "nothing_new": False, "attention": ["dead run Y"]})
    assert orchestrator_digest.main(s, ntfy=True, opener=opener) == 2
    assert opener.requests[0][0].data.decode() == "dead run Y"
    monkeypatch.setattr(orchestrator_digest, "digest", lambda *a, **k: {
        "lines": ["## Devices"], "model": {}, "nothing_new": False, "attention": []})
    assert orchestrator_digest.main(s, ntfy=True, opener=opener) == 0
    assert len(opener.requests) == 1
    capsys.readouterr()


# --- replay -----------------------------------------------------------------------


FIXTURE = """# AgentFlow digest

Newest first. `agentflow status` summarises this file.

- 2026-12-02 23:10 URGENT disk almost full
- 2026-12-02 23:05 Repo/B_Directive.md is Blocked
- 2026-12-02 10:05 Repo/C_Directive.md is Blocked
- 2026-12-02 10:04 Repo/C_Directive.md is Blocked
- 2026-12-02 10:03 Repo/C_Directive.md is Blocked
- 2026-12-02 09:00 tick: 3 dispatched
- 2026-12-01 12:00 test - needs-robert: approve the merge
- 2026-11-20 12:00 URGENT out of the window
not an entry line
"""


def test_replay_counts_by_day_kind_and_folds():
    cfg = notify_ntfy.NtfyConfig(max_per_hour=2)
    result = notify_ntfy.replay(FIXTURE, cfg, days=7)
    assert result["window"] == ["2026-11-26", "2026-12-02"]
    assert result["days"]["2026-12-01"] == {"urgent": 0, "blocked": 1, "quiet": 0,
                                            "rate": 0, "pushes": 1}
    assert result["days"]["2026-12-02"] == {"urgent": 1, "blocked": 2, "quiet": 1,
                                            "rate": 1, "pushes": 3}
    assert result["totals"] == {"entries": 7, "pushes": 4, "quiet": 1, "rate": 1,
                                "skipped": 1}
    text = notify_ntfy.format_replay(result, cfg)
    assert "total: 4 pushes from 7 entries" in text


def test_notify_replay_cli_on_a_fixture(tmp_path, monkeypatch, capsys):
    digest = tmp_path / "digest.md"
    digest.write_text(FIXTURE, encoding="utf-8")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "absent.toml"))

    def no_network(*a, **k):
        raise AssertionError("replay must not open a connection")
    monkeypatch.setattr(notify_ntfy.urllib.request, "urlopen", no_network)
    import argparse
    parser = argparse.ArgumentParser()
    replay_cli.add_parser(parser.add_subparsers(dest="cmd"))
    args = parser.parse_args(["notify-replay", "--digest", str(digest), "--json",
                              "--max-per-hour", "2"])
    assert replay_cli.dispatch(args) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["totals"]["pushes"] == 4
    args = parser.parse_args(["notify-replay", "--digest", str(digest), "--send", "urgent"])
    assert replay_cli.dispatch(args) == 0
    out = capsys.readouterr().out
    assert "send=urgent" in out and "total: 1 pushes" in out
    args = parser.parse_args(["notify-replay", "--digest", str(tmp_path / "nope.md")])
    assert replay_cli.dispatch(args) == 2


def test_config_registers_notify_ntfy(tmp_path):
    from agentflow_loop import config
    assert "notify" in config._KNOWN_SECTIONS
    assert config._KNOWN_KEYS["notify.ntfy"] >= {
        "enabled", "topic_url", "token_secret", "send", "quiet_hours",
        "max_per_hour", "timeout_s"}
    raw = {"notify": {"ntfy": {"enabled": True, "topic_url": TOPIC, "max_per_hour": 3}}}
    assert config._validate_strict(raw) == []
    cfg = notify_ntfy.load_cfg(SimpleNamespace(notify=config._read_notify(raw),
                                               secrets_file=None))
    assert cfg.active and cfg.max_per_hour == 3 and cfg.send == ("urgent", "blocked")
    assert notify_ntfy.load_cfg(SimpleNamespace()) == notify_ntfy.NtfyConfig()


def test_example_block_is_commented_and_generic():
    from agentflow_loop import config
    text = Path(config.REPO_ROOT / "agentflow.advanced.example.toml").read_text(encoding="utf-8")
    block = text[text.index("# [notify.ntfy]"):text.index("\n[web]")]
    assert "ntfy.example/<topic>" in block
    assert "works like a password" in block
    assert all(line.lstrip().startswith("#") or not line.strip()
               for line in block.splitlines())


def test_load_cfg_only_a_real_true_turns_it_on_and_a_bad_send_falls_back():
    from types import SimpleNamespace
    from agentflow_loop import notify_ntfy
    url = "https://ntfy.example/t"
    off = notify_ntfy.load_cfg(SimpleNamespace(
        notify={"ntfy": {"enabled": "false", "topic_url": url}}))
    assert off.enabled is False and not off.active
    bad = notify_ntfy.load_cfg(SimpleNamespace(
        notify={"ntfy": {"enabled": True, "send": 5, "topic_url": url}}))
    assert bad.active and bad.send == tuple(notify_ntfy.DEFAULT_SEND)
