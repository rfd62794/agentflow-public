"""mail_scrub: the fixture/report scrubber (Mailbox_Evals_Directive)."""

from pathlib import Path

from agentflow_loop import mail_eval, mail_scrub


def test_scrub_masks_each_class_and_is_idempotent():
    text = (
        "from alice@example.com to bob@corp.example.org\n"
        "hub at 10.0.0.4 and tailnet 100.64.1.5, also fe80::1ff:fe23:4567:890a\n"
        "sig: abc123def456 sigkey=\"k-zed\" mid=01JXYZABCDEF0123456789ABCD\n"
        "token 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcd\n"
        "-----BEGIN PGP MESSAGE-----\nabc123\n-----END PGP MESSAGE-----\n"
        "sealed: Zm9vYmFyMTIzNDU2Nzg5MA==\n"
        "plain prose survives"
    )
    out = mail_scrub.scrub(text)
    for gone in ("alice@example.com", "bob@corp.example.org", "10.0.0.4",
                 "fe80::1ff:fe23:4567:890a",
                 "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcd",
                 "abc123def456", "PGP MESSAGE", "Zm9vYmFyMTIzNDU2Nzg5MA=="):
        assert gone not in out, gone
    for kept in ("<email>", "<ip>", "<tailnet>", "<token>", "<id>", "<sealed>",
                 "plain prose survives"):
        assert kept in out, kept
    assert "100.64.1.5" not in out       # the tailnet label stands instead
    assert mail_scrub.scrub(out) == out  # idempotent


def test_scrub_drops_finance_mentions():
    for text in ("invoice #42 for the month",
                 "salary review next week",
                 "the bank details are attached",
                 "payroll is $5,000 this cycle",
                 "the account number is on the form",
                 "tax filing due friday"):
        assert mail_scrub.scrub(text) == "", text
    clean = "beat green; no finance here"
    assert mail_scrub.scrub(clean) == clean


def test_scrub_keeps_short_ids_and_plain_text():
    text = "Re #512 resolved - merge 77aa01c on both remotes"
    assert mail_scrub.scrub(text) == text


def test_cases_jsonl_carries_no_secret_shaped_strings():
    """The directive's fixture scan: no email, token-shaped run or sealed blob
    in any golden-case line (timestamps may still map to <ip> - not a secret)."""
    path = (Path(__file__).resolve().parents[3] / mail_eval.CASES_DIR
            / "cases.jsonl")
    raw = path.read_text(encoding="utf-8")
    for line in raw.splitlines():
        out = mail_scrub.scrub(line)
        for placeholder in ("<email>", "<token>", "<sealed>"):
            assert placeholder not in out, (placeholder, line[:80])


def test_scrub_masks_json_quoted_id_fields_and_base64_sig():
    js = '{"mid": "abc123", "sig": "xyz", "sigkey":"k1"}'
    out = mail_scrub.scrub(js)
    for gone in ("abc123", "xyz", "k1"):
        assert gone not in out, gone
    assert out.count("<id>") == 3
    assert mail_scrub.scrub(out) == out
    b64 = "A+B/" + "Zm9vYmFy" * 8 + "=="
    for form in ('"sig": "%s"' % b64, "sig: %s" % b64, "sig=%s" % b64):
        masked = mail_scrub.scrub(form)
        assert "A+B/" not in masked and "Zm9v" not in masked, form
        assert mail_scrub.scrub(masked) == masked
    assert mail_scrub.scrub("sig: x mid=y") == "sig: <id> mid=<id>"
