"""The deterministic silver redaction gate (spec §3.2, narrowed to client data plus
credentials). Everything synthetic, everything under tmp_path; fake secret shapes are
built by concatenation so no token-shaped literal exists in this file, and no secret
VALUE is ever asserted on - reasons name labels and variable names only."""

import pytest

from agentflow_loop import silver_gate
from agentflow_loop.silver_gate import gate, load_denylist, normalize, secret_fingerprints

GH_TOKEN = "gh" + "p_" + "f" * 30
FAKE_VALUE = "not-a-real-value-" + "q" * 24

#: One fake string per SECRET_PATTERNS entry - each fires its own pattern's rule.
PATTERN_FAKES = (
    ("github token", GH_TOKEN),
    ("github fine-grained token", "github_pa" + "t_" + "f" * 30),
    ("openai/anthropic-style key", "s" + "k-" + "f" * 30),
    ("groq key", "gs" + "k_" + "f" * 30),
    ("google api key", "AI" + "za" + "f" * 30),
    ("aws access key", "AK" + "IA" + "F" * 16),
    ("jwt", "ey" + "J" + "a" * 10 + "." + "b" * 10 + "." + "c" * 10),
    ("private key block", "-----BEGIN " + "RSA " + "PRIVATE KEY-----"),
    ("bearer header", "Authorization:" + " Bearer " + "x" * 20),
)


def test_pattern_fakes_cover_every_secret_pattern():
    assert {label for label, _ in PATTERN_FAKES} == \
        {label for label, _ in silver_gate.SECRET_PATTERNS}


def test_normalize_rewrites_paths_emails_and_tailnet_ips():
    assert normalize(r"C:\Users\alice\wt\a") == r"~\wt\a"
    assert normalize("/c/Users/bob/x") == "~/x"
    assert normalize("mail robert@example.com") == "mail <email>"
    assert normalize("hub http://100.64.10.1:8789") == "hub http://<tailnet-ip>:8789"
    assert normalize("8.8.8.8") == "8.8.8.8"


@pytest.mark.parametrize("label,fake", PATTERN_FAKES,
                         ids=[label for label, _ in PATTERN_FAKES])
def test_secret_patterns_quarantine_with_a_named_reason(label, fake):
    row = {"refused": [{"tool": "exec",
                        "command": "curl -H 'h: " + fake + "' x"}]}
    clean, reasons = gate(row, {}, ())
    assert clean is None
    assert f"secret pattern ({label}) in refused[0].command" in reasons
    assert fake not in " ".join(reasons)


def test_secret_value_fingerprint_hits_by_name(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("GROQ_API_KEY=" + FAKE_VALUE + "\n# comment\n\n",
                       encoding="utf-8")
    fps = secret_fingerprints(secrets)
    assert list(fps) == ["GROQ_API_KEY"]
    assert FAKE_VALUE not in repr(fps)
    row = {"first_tool_calls": [{"command": "run " + FAKE_VALUE + " done"}]}
    clean, reasons = gate(row, fps, ())
    assert clean is None
    assert "secret value (GROQ_API_KEY) in first_tool_calls[0].command" in reasons
    assert FAKE_VALUE not in " ".join(reasons)


def test_short_values_are_never_fingerprinted(tmp_path):
    secrets = tmp_path / "secrets.env"
    secrets.write_text("X=abc\n", encoding="utf-8")
    fps = secret_fingerprints(secrets)
    assert list(fps) == ["X"]
    clean, reasons = gate({"directive": "abc", "data_class": "personal"}, fps, ())
    assert reasons == [] and clean["redaction"] == silver_gate.RULES_VERSION


def test_denylist_quarantines_case_insensitively_without_echoing_the_term(tmp_path):
    state = tmp_path / "state"
    (state / "evals").mkdir(parents=True)
    (state / "evals" / "denylist.txt").write_text("Acme Corp\n", encoding="utf-8")
    deny = load_denylist(state)
    clean, reasons = gate({"directive": "acme corp cutover", "data_class": "team"},
                          {}, deny)
    assert clean is None
    assert reasons == ["denylist term in directive"]
    assert "acme" not in " ".join(reasons)


def test_clean_row_passes_with_redaction_stamped():
    row = {"attempt_id": "R/A.md@2026-09-24 10:00", "repo": "R", "directive": "A.md",
           "install": "personal-laptop", "data_class": "personal",
           "first_tool_calls": [{"command": "git status"}],
           "refused": [], "gaps": ["no session"], "redaction": None}
    clean, reasons = gate(row, {}, ())
    assert reasons == []
    assert clean["redaction"] == silver_gate.RULES_VERSION
    assert clean["attempt_id"] == row["attempt_id"]
    assert clean["first_tool_calls"] == row["first_tool_calls"]
    assert clean["gaps"] == row["gaps"]


def test_missing_secrets_and_denylist_files_are_empty_not_errors(tmp_path):
    assert secret_fingerprints(None) == {}
    assert secret_fingerprints(tmp_path / "nope.env") == {}
    assert load_denylist(tmp_path / "no-state") == ()
    clean, reasons = gate({"directive": "x", "data_class": "team"}, {}, ())
    assert reasons == [] and clean["redaction"] == silver_gate.RULES_VERSION


@pytest.mark.parametrize("data_class", [None, "", "Personal", "client", "unknown"],
                         ids=["missing", "empty", "wrong-case", "client", "unknown"])
def test_a_row_whose_data_class_is_unproven_is_quarantined(data_class):
    """Fail closed (Silver_D1 amendment, 2026-10-01): a row the gate cannot place in
    personal or team never reaches the export, even when nothing else hits."""
    row = {"directive": "x", "refused": []}
    if data_class is not None:
        row["data_class"] = data_class
    clean, reasons = gate(row, {}, ())
    assert clean is None
    assert reasons == ["unproven data_class"]


@pytest.mark.parametrize("data_class", silver_gate.DATA_CLASSES)
def test_both_stamped_classes_pass(data_class):
    clean, reasons = gate({"directive": "x", "data_class": data_class}, {}, ())
    assert reasons == [] and clean["data_class"] == data_class
