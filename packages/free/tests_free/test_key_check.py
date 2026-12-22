"""The read-only OpenRouter /key + /credits probe and its classification."""

import json
import urllib.error
import urllib.request

from agentflow_free import key_check

KEY_URL = "https://openrouter.ai/api/v1/key"
CREDITS_URL = "https://openrouter.ai/api/v1/credits"
SECRET = "or-test-key-that-must-not-leak"


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def payload_doc():
    return {
        "key": {"is_free_tier": False, "limit": None, "limit_remaining": None},
        "credits": {"total_credits": 10, "total_usage": 0.6},
    }


def test_probe_does_two_read_only_gets_and_returns_only_the_data_dicts():
    seen = []

    def opener(req, timeout=None):
        seen.append((req.full_url, req.get_method(), req.get_header("Authorization"),
                     req.get_header("User-agent"), timeout))
        if req.full_url.endswith("/key"):
            return FakeResponse({"data": payload_doc()["key"]})
        return FakeResponse({"data": payload_doc()["credits"]})

    assert key_check.probe(SECRET, opener=opener, timeout=3) == payload_doc()
    assert seen == [
        (KEY_URL, "GET", f"Bearer {SECRET}", "agentflow-free/1", 3),
        (CREDITS_URL, "GET", f"Bearer {SECRET}", "agentflow-free/1", 3),
    ]


def test_probe_is_none_when_either_get_fails():
    def credits_down(req, timeout=None):
        if req.full_url.endswith("/credits"):
            raise urllib.error.URLError("down")
        return FakeResponse({"data": payload_doc()["key"]})

    assert key_check.probe(SECRET, opener=credits_down) is None
    assert key_check.probe(SECRET, opener=lambda req, timeout=None: FakeResponse({}, status=429)) is None


def test_probe_is_none_on_malformed_json_or_a_missing_data_object():
    class BadJson(FakeResponse):
        def read(self):
            return b"not json"

    assert key_check.probe(SECRET, opener=lambda req, timeout=None: BadJson({})) is None
    assert key_check.probe(SECRET, opener=lambda req, timeout=None: FakeResponse({"data": []})) is None


def test_the_key_is_not_copied_onto_a_redirected_request():
    seen = {}

    def opener(req, timeout=None):
        seen["request"] = req
        if req.full_url.endswith("/key"):
            return FakeResponse({"data": payload_doc()["key"]})
        return FakeResponse({"data": payload_doc()["credits"]})

    assert key_check.probe(SECRET, opener=opener) == payload_doc()
    redirected = urllib.request.HTTPRedirectHandler().redirect_request(
        seen["request"], None, 302, "Found", {}, "http://other.example/steal")
    assert redirected is not None
    assert redirected.get_header("Authorization") is None
    assert SECRET not in repr(redirected.header_items())


def test_classify_the_measured_document_fails_closed_toward_the_warning():
    report = key_check.classify(payload_doc(), 212)
    assert report.is_free_tier is False
    assert report.free_requests_used == 212
    assert report.credits_purchased == 10.0
    assert report.credits_remaining == 9.4
    assert report.limit_remaining is None
    assert report.can_spend is True
    assert report.spent_today is None


def test_zero_remaining_credit_cannot_spend():
    doc = payload_doc()
    doc["credits"] = {"total_credits": 10, "total_usage": 10}
    assert key_check.classify(doc, 0).can_spend is False


def test_a_zero_spend_limit_cannot_spend_but_null_means_no_limit():
    doc = payload_doc()
    doc["key"]["limit_remaining"] = 0
    assert key_check.classify(doc, 0).can_spend is False
    doc["key"]["limit_remaining"] = None
    assert key_check.classify(doc, 0).can_spend is True


def test_a_malformed_document_is_unknown_and_unknown_can_spend():
    report = key_check.classify({"key": "bad", "credits": []}, "3")
    assert report.is_free_tier is None
    assert report.credits_purchased is None
    assert report.credits_remaining is None
    assert report.can_spend is True


def test_the_secret_is_not_in_the_probe_return_value():
    echoed_key = dict(payload_doc()["key"], label=f"owner label {SECRET}")

    def opener(req, timeout=None):
        if req.full_url.endswith("/key"):
            return FakeResponse({"data": echoed_key})
        return FakeResponse({"data": payload_doc()["credits"]})

    returned = key_check.probe(SECRET, opener=opener)
    assert SECRET not in json.dumps(returned)
