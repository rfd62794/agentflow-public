from agentflow_web import security

T = "tok"


def test_token_is_made_once_and_kept(tmp_path):
    a = security.load_token(tmp_path)
    assert len(a) >= 32 and security.load_token(tmp_path) == a


def test_post_needs_token_and_own_origin():
    ok = {"Origin": "http://127.0.0.1:8787"}
    assert security.allowed_post(ok, T, T, 8787)
    assert security.allowed_post({"Origin": "http://localhost:8787"}, T, T, 8787)
    assert not security.allowed_post(ok, "wrong", T, 8787)
    assert not security.allowed_post({"Origin": "http://evil.example"}, T, T, 8787)
    assert not security.allowed_post({"Origin": "http://127.0.0.1:9999"}, T, T, 8787)


def test_referer_is_the_fallback_when_origin_is_absent():
    assert security.allowed_post({"Referer": "http://127.0.0.1:8787/queue"}, T, T, 8787)
    assert not security.allowed_post({"Referer": "http://127.0.0.1:87870/x"}, T, T, 8787)
    assert not security.allowed_post({}, T, T, 8787)


def test_a_non_ascii_token_is_refused_not_an_error():
    assert not security.allowed_post({"Origin": "http://127.0.0.1:8787"}, "tök", T, 8787)
