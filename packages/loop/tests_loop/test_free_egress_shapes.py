"""The egress shape matrix: one case per fake-secret shape, through the one
shared entry (free_shadow_scrub.egress) that agentflow_free.client's egress
hook now applies to every provider-bound prompt.

The shapes were the PR #813 privacy fix's list plus the four gaps the
second-round review named: bare `basic <b64>` credentials, email addresses
(masked to [email]), `curl -u`/`--user` arguments and standalone hex/base64
blobs. The hex/base64 rules keep a 40-char git SHA and prose intact -
they only fire on >=64-char runs and >=40-char base64 blobs.

Fake secrets only: every value is built in the test from fragments, so no
scanner flags a real key.
"""

import time

import pytest

from agentflow_loop import free_egress, free_egress_shapes, free_shadow_scrub


def scrubbed(text, **kw):
    return free_shadow_scrub.egress(text, **kw)


# One fake per shape. Each line is deliberately bare - no `name:` prefix - so
# only the named rule can mask it (a `: ` separator would let the generic
# >=16-char pass claim the save and hide a missing shape).
FAKES = {
    "sk": "sk-" + "aB3xY7" * 4,
    "sk_proj": "sk-proj-" + "Qm2vL8" * 4,
    "jwt": "eyJhbGci9" + "." + "eyJzdWIx" + "." + "c2lnbmF0dXJl",
    "akia": "AKIA" + "0BCD" * 4,
    "asia": "ASIA" + "9XYZ" * 4,
    "ghp": "ghp_" + "zQ9wE7" * 4,
    "gho": "gho_" + "rT5yU8" * 4,
    "ghs": "ghs_" + "iO2pA6" * 4,
    "xoxb": "xoxb-123456-ab12cd34ab12cd34",
    "pgp": "-----BEGIN PGP PRIVATE KEY BLOCK-----\n" + "qAA1" * 8
           + "\n-----END PGP PRIVATE KEY BLOCK-----",
    "unc": "\\\\fs01\\share\\Users\\jdoe9\\docs",
    "home": "C:\\Users\\realperson99\\proj",
    "basic": "basic " + "dXNlcjA" * 4,
    "email": "mail ci.bot42@fake-mail.example about it",
    "curl_u": "curl -u fakebot:passw0rd9 https://x.invalid/",
    "curl_user": "curl --user fakebot2:passw0rd8 https://x.invalid/",
    "hex64": "ab12" * 16,
    "b64": "Xq7_Zm9v" * 6,
}

# The substring that must be gone - where the fake embeds framing text the
# probe is just the secret, not the whole line.
PROBES = {
    "pgp": "qAA1" * 8,
    "unc": "jdoe9",
    "home": "realperson99",
    "basic": "dXNlcjA" * 4,
    "email": "ci.bot42",
    "curl_u": "passw0rd9",
    "curl_user": "passw0rd8",
}


@pytest.mark.parametrize("name", sorted(FAKES))
def test_every_shape_is_masked(name):
    probe = PROBES.get(name, FAKES[name])
    out = scrubbed("tail line one\n" + FAKES[name] + "\ntail line two\n")
    assert probe not in out, name


def test_email_masks_to_the_email_token():
    out = scrubbed(FAKES["email"])
    assert "[email]" in out and "ci.bot42" not in out


def test_curl_user_args_keep_the_command_lose_the_credential():
    out = scrubbed(FAKES["curl_u"])
    assert "curl -u [redacted]" in out and "passw0rd9" not in out
    out = scrubbed(FAKES["curl_user"])
    assert "curl --user [redacted]" in out and "passw0rd8" not in out


def test_basic_inside_an_authorization_header_stays_masked():
    out = scrubbed("Authorization: Basic " + "dXNlcjA" * 4)
    assert "dXNlcjA" not in out


def test_a_40_char_git_sha_survives():
    sha = "deadbeef" * 5
    out = scrubbed(f"commit {sha} landed; the diff is under review")
    assert sha in out


def test_a_normal_review_sentence_survives_verbatim():
    text = ("Review the diff in packages/loop/agentflow_loop/scrub.py; "
            "spec: https://example.com/evals/x and the notes in "
            "docs/ROADMAP.md for context")
    assert scrubbed(text) == text


def test_scrub_runs_before_truncation():
    """A secret cut mid-token by a head-slice no longer matches its shape -
    truncating first would let its prefix through, so limit applies last.
    (The padding is short `x ` pairs: one long run would itself be a blob.)"""
    secret = "sk-proj-" + "Qm2vL8" * 4
    padded = "x " * 100 + secret                    # the secret sits across the cut
    out = scrubbed(padded, limit=210)
    assert len(out) == 210 and secret not in out and "sk-proj" not in out
    out = scrubbed(secret + " " + "y " * 100, limit=40)
    assert len(out) == 40 and secret not in out and "[redacted]" in out


def test_egress_is_idempotent():
    text = "\n".join(FAKES.values())
    once = scrubbed(text)
    assert scrubbed(once) == once


def test_egress_text_is_the_hooked_entry_point():
    """free_egress.egress_text - the function client.ask's hook wraps - applies
    the same scrub, honouring settings.secrets_file."""
    out = free_egress.egress_text(FAKES["sk"] + " and " + FAKES["home"])
    assert FAKES["sk"] not in out and "realperson99" not in out


@pytest.mark.parametrize(
    "adversarial", ["a.a.a." * 8000, "curl " * 8000], ids=["dotted", "curl"])
def test_egress_is_linear_on_adversarial_input(adversarial):
    """50k chars of dotted-atom / repeated-`curl ` text must not go quadratic
    in the email and curl -u regexes (ReDoS review finding). Times the egress
    shapes themselves: scrub.scrub_text (unchanged here) has its own
    quadratic hint-assignment patterns, tracked separately."""
    start = time.perf_counter()
    out = adversarial
    for rx, repl in free_egress_shapes.SHAPES:
        out = rx.sub(repl, out)
    assert time.perf_counter() - start < 1.0


@pytest.mark.parametrize("slug", [
    "agentflow-scrub-provider-call-sites-directive",
    "Fix_the_flaky_test_in_the_loop_package_please_now",
])
def test_long_kebab_and_snake_slugs_survive(slug):
    assert slug in scrubbed(f"branch {slug} is under review")


def test_a_random_64_char_base64_blob_is_masked():
    blob = "Zk9xW3mT7vB2nR8yL5cD1hJ4pS6aG0eF+uXiOKtVwQzMbNsYdHrCjAlEgPo="
    assert len(blob) >= 60
    out = scrubbed(f"token {blob} leaked")
    assert blob not in out
    assert "[redacted]" in out


def test_a_44_char_mixed_case_digit_token_is_masked():
    tok = "Q7mZx2VbN8kLp4RtY6wHc9DfG3sJa5UeI1oXyBnMqWvE"
    assert tok not in scrubbed(f"key {tok} here")
