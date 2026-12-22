"""call_meta: the usage-row attribution labels (caller, repo), the failure
class vocabulary, account-id redaction, and the repo_scope contextvar seam."""

import urllib.error

import pytest

from agentflow_free import call_meta


# ---- error_class --------------------------------------------------------------

@pytest.mark.parametrize("status,expected", [
    (400, "bad_request"), (401, "auth"), (402, "payment"), (403, "auth"),
    (404, "not_found"), (408, "timeout"), (413, "bad_request"),
    (418, "http_error"), (422, "bad_request"), (429, "rate_limit"),
    (500, "server"), (502, "server"), (503, "server"),
])
def test_error_class_from_http_status(status, expected):
    assert call_meta.error_class(status) == expected


@pytest.mark.parametrize("exc,expected", [
    (TimeoutError("t"), "timeout"),
    (urllib.error.URLError("down"), "network"),
    (urllib.error.URLError(TimeoutError("t")), "timeout"),   # reason wins
    (ConnectionError("reset"), "network"),
    (ValueError("bad json"), "malformed_response"),
    (RuntimeError("wut"), "error"),
])
def test_error_class_from_exception(exc, expected):
    assert call_meta.error_class(exc=exc) == expected


def test_error_class_status_beats_exception():
    assert call_meta.error_class(401, ValueError("x")) == "auth"


# ---- redact_ids ---------------------------------------------------------------

@pytest.mark.parametrize("raw", ["user_abc123def", "org_Z9x8y7w6", "key_kk77jj88hh"])
def test_redact_ids_masks_account_ids(raw):
    assert call_meta.redact_ids(f"User not found ({raw})") == \
        f"User not found ({raw.split('_')[0]}_[redacted])"


def test_redact_ids_leaves_clean_text_alone():
    assert call_meta.redact_ids("rate limited: try later") == \
        "rate limited: try later"
    assert call_meta.redact_ids(None) == ""
    # a short suffix is not an id
    assert "user_ab12" in call_meta.redact_ids("user_ab12")


def test_redact_ids_runs_the_registered_token_scrub():
    """The wider token shapes arrive by injection (agentflow_free cannot
    import agentflow_loop - the loop registers the scrubber via
    free_egress.register()): a registered hook's output is what persists."""
    call_meta.set_token_scrub(lambda t: t.replace("sk-LEAK", "[redacted]"))
    try:
        assert call_meta.redact_ids("denied (key_abc123zz) token sk-LEAK") == \
            "denied (key_[redacted]) token [redacted]"
    finally:
        call_meta.set_token_scrub(None)


def test_redact_ids_degrades_when_the_hook_is_absent_or_raising():
    """A raising or non-str hook is ignored - the redaction seam degrades to
    the account-id pass and never blocks the write."""
    def boom(text):
        raise RuntimeError("scrub exploded")

    call_meta.set_token_scrub(boom)
    try:
        assert call_meta.redact_ids("key_abc123zz sk-LEAK") == \
            "key_[redacted] sk-LEAK"
        call_meta.set_token_scrub(lambda text: 42)
        assert call_meta.redact_ids("key_abc123zz sk-LEAK") == \
            "key_[redacted] sk-LEAK"
    finally:
        call_meta.set_token_scrub(None)


# ---- label / caller_name --------------------------------------------------------

def test_label_joins_names_and_skips_empty():
    assert call_meta.label("Repo") == "Repo"
    assert call_meta.label(["Repo", "Other"]) == "Repo,Other"
    assert call_meta.label(["  Repo  ", ""]) == "Repo"
    assert call_meta.label(None) is None
    assert call_meta.label("") is None
    assert call_meta.label([]) is None
    assert call_meta.label(42) is None


def test_label_truncates_at_200_chars():
    assert len(call_meta.label("x" * 500)) == 200


def test_caller_name_is_module_dot_function():
    assert call_meta.caller_name() == "test_call_meta.test_caller_name_is_module_dot_function"


def test_repo_scope_sets_and_restores():
    assert call_meta.current_repo() is None
    with call_meta.repo_scope("Repo"):
        assert call_meta.current_repo() == "Repo"
        with call_meta.repo_scope("Inner"):
            assert call_meta.current_repo() == "Inner"
        assert call_meta.current_repo() == "Repo"
    assert call_meta.current_repo() is None
