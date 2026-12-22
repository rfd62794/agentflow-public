"""merge_defer.defer_reason - the pure defer-or-pass decision, one row per check.

Every row takes the same all-good MergeFacts and flips one thing; the only
rows allowed to return None are the ones that flipped nothing.
"""

import atexit
import dataclasses
import functools
import json
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import merge_defer, merge_ready, review_step, verify_result_sig

H = "a" * 40
H2 = "c" * 40

GOOD = dict(
    repo="AgentFlow", actor="devin-overseer", is_draft=False, base="main",
    expected_base="main", mergeable="MERGEABLE", head=H,
    verified_sha=H[:12], files=["src/x.py"],
    diff="diff --git a/src/x.py b/src/x.py\n+value = 1\n",
    comment_bodies=["looks good"],
    report={"sha": H, "safe": True,
            "line": "safe-merge: verified aaaaaaa - suite -> 5 passed",
            "reasons": []},
    verdict={"verdict": "MERGE"}, lookup_errors=[], branch="directive/demo",
    directive_status=None)


def facts(**over):
    base = dict(GOOD)
    base.update(over)
    return merge_defer.MergeFacts(**base)


ROWS = [
    ("a protected repo", dict(repo="ProtectedLists")),
    ("the other protected repo", dict(repo="ProtectedApp")),
    ("a blog repo", dict(repo="rfd-blog-engine")),
    ("a blog path", dict(files=["blog/post.md"])),
    ("a posts path", dict(files=["posts/2026-10-06-x.md"])),
    ("an allow-list hold", dict(files=["packages/queue/devin_rules.json"])),
    ("a sandbox hold",
     dict(files=["packages/queue/directive_queue_mcp/sandbox.py"])),
    ("an AGENTS.md hold", dict(files=["AGENTS.md"])),
    ("a dependency hold", dict(files=["pyproject.toml"], diff="")),
    ("a deploy path", dict(files=["deploy.sh"])),
    ("an assets path", dict(files=["assets/logo.png"])),
    ("a scene path", dict(files=["game/scene_one.py"])),
    ("a secrets file", dict(files=["config/.env"])),
    ("a draft", dict(is_draft=True)),
    ("the wrong base", dict(base="dev")),
    ("a needs-robert comment", dict(comment_bodies=["needs-robert: look"])),
    ("a CONFLICTING pr", dict(mergeable="CONFLICTING")),
    ("an UNKNOWN pr", dict(mergeable="UNKNOWN")),
    ("no mergeable field", dict(mergeable=None)),
    ("a moved verified sha", dict(verified_sha=H2[:12])),
    ("no verified sha", dict(verified_sha=None)),
    ("a too-short verified sha", dict(verified_sha="abc123")),
    ("no stored report", dict(report=None)),
    ("an unsafe stored report",
     dict(report={"sha": H, "safe": False, "reasons": ["2 failed"]})),
    ("no stored verdict", dict(verdict=None)),
    ("a NEEDS_CHANGES verdict", dict(verdict={"verdict": "NEEDS_CHANGES"})),
    ("a files lookup that failed", dict(files=None)),
    ("a diff lookup that failed", dict(diff=None)),
    ("a comments lookup that failed", dict(comment_bodies=None)),
    ("recorded lookup errors", dict(lookup_errors=["comments"])),
    ("an unknown actor", dict(actor="unknown")),
    ("an empty actor", dict(actor="")),
    ("a dispatched actor", dict(actor="dispatched")),
    ("the old cli actor", dict(actor="cli")),
    ("a missing actor", dict(actor=None)),
]


@pytest.mark.parametrize("label,over", ROWS, ids=[r[0] for r in ROWS])
def test_each_doubt_defers(label, over, monkeypatch):
    # protection is opt-in now (2026-10-12): the two protected rows name the set
    monkeypatch.setattr(merge_ready, "PROTECTED",
                        {"ProtectedLists", "ProtectedApp"})
    assert merge_defer.defer_reason(facts(**over)), label


def test_a_clean_pr_defers_nothing():
    assert merge_defer.defer_reason(facts()) is None


def test_a_declared_class_requires_its_floor_on_the_stored_report():
    """Item 8: the recorded effective tier must meet the row's `| Change class
    |` floor - a `full`-declared row cannot merge on a docs-tier verdict, and
    an unrecorded or weaker tier defers rather than merges."""
    docs_report = {"sha": H, "safe": True, "tier": "docs", "reasons": []}
    assert merge_defer.defer_reason(facts(declared_class="full",
                                          report=docs_report))
    assert merge_defer.defer_reason(facts(declared_class="patch",
                                          report=dict(docs_report, tier="skip")))
    assert merge_defer.defer_reason(facts(declared_class="feature",
                                          report=dict(docs_report)))
    # a patch declaration accepts a docs-or-better effective tier
    assert merge_defer.defer_reason(facts(declared_class="patch",
                                          report=docs_report)) is None
    # an already-merged verdict is settled fact: exempt from the floor check
    merged = dict(docs_report, tier="merge-evidence")
    assert merge_defer.defer_reason(facts(declared_class="full",
                                          report=merged)) is None
    # and no declaration at all keeps the old check set entirely
    assert merge_defer.defer_reason(facts(report=docs_report)) is None


def test_a_merge_with_nits_verdict_still_passes():
    assert merge_defer.defer_reason(
        facts(verdict={"verdict": "MERGE_WITH_NITS"})) is None


def test_every_field_defaulted_still_defers():
    assert merge_defer.defer_reason(merge_defer.MergeFacts())


def test_a_secrets_looking_added_line_defers_without_quoting_it():
    reason = merge_defer.defer_reason(
        facts(diff="diff --git a/x.py b/x.py\n+api_key = \"abc123\"\n"))
    assert reason and "abc123" not in reason


def test_a_token_looking_added_line_defers():
    assert merge_defer.defer_reason(
        facts(diff="diff --git a/x.py b/x.py\n+t = \"ghp_"
                   + "aB3xY7" * 4 + "\"\n"))


# Real-shaped fakes, built from parts like the scrubber fixtures - never a
# live token. Each still defers with the token-shaped-string label.
@pytest.mark.parametrize("token", [
    "ghp_" + "aB3xY7" * 4,
    "ghu_" + "aB3xY7" * 4,
    "github_pat_" + "aB3xY7" * 4,
    "sk-" + "aB3xY7" * 4,
    "sk-proj-" + "aB3xY7" * 4,
    "xoxb-" + "aB3xY7" * 4,
    "xoxb-" + "1234-5678-",
    "xapp-" + "aB3xY7" * 4,
    "AKIA" + "0BCD" * 4,
    "ASIA" + "9XYZ" * 4,
    "AIza" + "b8C2dE" * 6,
    "eyJ" + "aB3xY7" * 3 + "." + "cD4eF8" * 3 + "." + "gH9iJ0" * 3,
])
def test_a_real_shaped_token_still_defers(token):
    reason = merge_defer.defer_reason(
        facts(diff=f"diff --git a/x.py b/x.py\n+t = \"{token}\"\n"))
    assert reason == "secrets-looking added line (token-shaped string)"


# A bare prefix is a shape fragment, not a token: the scrubber's own source
# and tests (PR #861) must clear the gate.
@pytest.mark.parametrize("line", [
    '+prefix = f"sk-{cls}-"',
    '+# strings like sk- and ghp_ get scrubbed',
    '+_RES = (r"ghp_|gho_|sk-|AKIA")',
    '+FAKES = ("sk-proj-", "ghu_", "xoxb-", "xapp-")',
    '+    "sk-" + "aB3xY7" * 4,',
    '+t = "ASIA2026CONFERENCECODE"',
])
def test_a_bare_prefix_mention_does_not_defer(line):
    assert merge_defer.defer_reason(
        facts(diff=f"diff --git a/x.py b/x.py\n{line}\n")) is None


# PR #867 review: the leading \b let a token slip whenever a word char sat
# against the prefix - 'X_ghp_', '9ghp_', 'tokenghp_', 'KEY_AKIA...' and the
# 'n'/'t' of a literal "\n"/"\t" two-char escape in quoted source all stayed
# invisible. The distinctive prefixes are unanchored now; sk-/AKIA/ASIA keep
# only (?<![A-Za-z0-9]), so a '_'-glued id or token still defers.
@pytest.mark.parametrize("line", [
    '+log = "tok\\nghp_' + "aB3xY7" * 6 + '"',
    '+log = "tok\\tgho_' + "aB3xY7" * 6 + '"',
    '+X_ghp_' + "aB3xY7" * 6,
    '+tokenghp_' + "aB3xY7" * 6,
    '+9ghp_' + "aB3xY7" * 6,
    '+pre_github_pat_' + "aB3xY7" * 6,
    '+q_xoxb-' + "aB3xY7" * 4,
    '+myxapp-' + "aB3xY7" * 4,
    '+KEY_AKIA' + "ABCD" * 4,
    '+K_ASIA' + "9XYZ" * 4,
    '+not_AIza' + "b8C2dE" * 6,
    '+X_sk-' + "aB3xY7" * 4,
    '+_sk-proj-' + "aB3xY7" * 4,
    '+old.eyJ' + "aB3xY7" * 3 + "." + "cD4eF8" * 3 + "." + "gH9iJ0" * 3,
])
def test_a_token_glued_to_a_word_char_still_defers(line):
    reason = merge_defer.defer_reason(
        facts(diff=f"diff --git a/x.py b/x.py\n{line}\n"))
    assert reason == "secrets-looking added line (token-shaped string)"


# The flip side of the (?<![A-Za-z0-9]) anchor on the prose-risky prefixes:
# 'sk-'/'AKIA'/'ASIA' glued to a letter or digit is read as prose (disk-,
# task-, a BAKIA code). The accepted edge: the 'n' of a literal "\n" escape
# is a word char too, so "\nsk-<token>" in quoted source still clears - the
# reviewer kept the anchor anyway; dropping it would re-open word hits.
@pytest.mark.parametrize("line", [
    '+mysk-' + "aB3xY7" * 4,
    '+key = "disk-' + "aB3xY7" * 4 + '"',
    '+task-proj-' + "aB3xY7" * 4,
    '+BAKIA' + "0BCD" * 4,
    '+log = "t\\nsk-' + "aB3xY7" * 4 + '"',
])
def test_a_word_embedded_short_prefix_does_not_defer(line):
    assert merge_defer.defer_reason(
        facts(diff=f"diff --git a/x.py b/x.py\n{line}\n")) is None


def test_a_private_key_block_line_still_defers():
    marker = "-----BEGIN PGP PRI" + "VATE KEY BLOCK-----"
    reason = merge_defer.defer_reason(
        facts(diff=f"diff --git a/k b/k\n+{marker}\n"))
    assert reason == "secrets-looking added line (private key block)"


def test_the_tool_own_needs_robert_note_is_not_a_fresh_hold():
    """A `needs-robert:` body this command posted carries the Posted-by mark -
    re-reading it must not hide the original reason it was deferred for."""
    ours = ("needs-robert: no verified sha on record\n\n"
            "Posted by `agentflow merge` as devin-overseer.\n")
    assert merge_defer.defer_reason(facts(comment_bodies=[ours])) is None
    assert merge_defer.defer_reason(
        facts(comment_bodies=["needs-robert: have a look"])) is not None


def test_the_tools_comment_prefix_is_recognised():
    assert merge_defer.hold_comment(["needs-robert: x"])
    assert not merge_defer.hold_comment(
        ["needs-robert: x\n\nPosted by `agentflow merge` as devin-overseer."])


def test_verified_sha_in_reads_the_safe_merge_line():
    bodies = ["safe-merge: verified aaaa1111 - suite -> 5 passed",
              "safe-merge: verified bbbb2222 - suite -> 6 passed"]
    assert merge_defer.verified_sha_in(bodies) == "bbbb2222"
    assert merge_defer.verified_sha_in(["nothing here"]) is None
    assert merge_defer.verified_sha_in(None) is None


def test_gather_facts_without_a_fresh_base_seam_defers_on_unknown():
    """Seams that cannot resolve the remote's tip of the base (no
    remote_head) must not let the merge-tree fallback settle against a
    possibly-stale local ref: gh's UNKNOWN stands and the PR defers."""
    view = {"mergeable": "UNKNOWN", "isDraft": False, "baseRefName": "main",
            "files": [{"path": "src/x.py"}],
            "comments": [{"body": "looks fine",
                          "author": {"login": "robert"},
                          "createdAt": "2026-10-12T00:00:00Z"}]}
    sm = SimpleNamespace(gh=lambda *a: json.dumps({"mergeable": "UNKNOWN"}),
                         git=lambda repo, *a: (0, "tree-oid\n"),
                         sleep=lambda s: None)          # no remote_head seam
    gathered = merge_defer.gather_facts(
        view, repo="AgentFlow", actor="devin-overseer", expected_base="main",
        n=7, branch="directive/demo", head=H, settings=None, seams=sm,
        slug="o/r", repo_root="/r")
    assert gathered.mergeable == "UNKNOWN"
    assert gathered.mergeable_base_sha is None
    assert merge_defer.defer_reason(gathered) == \
        "gh reports mergeable=UNKNOWN, not MERGEABLE"


PEER = dict(
    report={"sha": H, "safe": True, "tier": "peer-comment",
            "verifier": "tower-gh", "reasons": []},
    trusted_logins=frozenset({"tower-gh"}), builder="devin")
REVIEWED = {"verdict": "MERGE", "source": "review-comment", "login": "tower-gh",
            "sha": H}


def _reviewed(root, repo, branch="b"):
    """A reviewer's stored verdict at H - the half no test result supplies."""
    review_step.save_verdict(root, repo, branch, H, {"verdict": "MERGE", "sha": H})


def test_a_bound_review_comment_passes_and_a_loose_one_defers():
    """The gate re-checks what review_at already filtered: a review comment
    passes only bound to the report's sha with a trusted login, and an
    untrusted login, a sha mismatch, or a MergeFacts carrying no trusted set
    all defer with the merge-eligible reason. A verdict built from the peer's
    test line is refused whatever it carries."""
    good = {**PEER, "verdict": REVIEWED}
    assert merge_defer.defer_reason(facts(**good)) is None
    for loose in (
            {**good, "verdict": {**REVIEWED, "login": "someone-else"}},
            {**good, "verdict": {**REVIEWED, "sha": H2}},
            {**good, "verdict": {k: v for k, v in REVIEWED.items() if k != "sha"}},
            {**good, "trusted_logins": None},
            {**good, "verdict": {**REVIEWED, "source": "peer-comment"}}):
        reason = merge_defer.defer_reason(facts(**loose))
        assert "the review verdict does not make this merge eligible" in reason
    # and a peer verifier who is also the builder is refused outright
    assert "verifier is the builder" in merge_defer.defer_reason(
        facts(**{**good, "builder": "tower-gh"}))
    assert "builder unknown" in merge_defer.defer_reason(
        facts(**{**good, "builder": None}))


def test_gather_facts_takes_a_peer_line_as_report_only_and_carries_trust(tmp_path):
    """The peer line is the verify record, never the review; the settings'
    trusted logins move onto MergeFacts so _first_reason feeds the gate the
    set it re-checks against."""
    st = SimpleNamespace(state_dir=tmp_path, reviews=tmp_path / "r",
                         accounts={"claude": {"github": "tower-gh"}})
    line = f"safe-merge: verified {H[:12]} - suite 1228 passed, 0 failed"
    view = {"mergeable": "MERGEABLE", "isDraft": False, "baseRefName": "main",
            "files": [], "comments": [{"body": line,
                                       "author": {"login": "tower-gh"},
                                       "createdAt": "2026-10-10T18:00:00Z"}]}
    sm = SimpleNamespace(diff=lambda n: "", sleep=lambda s: None,
                         git=lambda *a: (0, ""))
    facts_ = merge_defer.gather_facts(
        view, repo="ExampleScraper", actor="devin-overseer",
        expected_base="main", n=22, branch="b", head=H, settings=st,
        seams=sm, slug="o/x", repo_root=tmp_path, builder="devin")
    assert facts_.report["tier"] == "peer-comment" and facts_.verdict is None
    assert facts_.report["verifier_account"] == "claude"
    assert facts_.trusted_logins == frozenset({"tower-gh"})
    assert "no stored review verdict" in merge_defer.defer_reason(facts_)


# --- hold-clear (Robert, 2026-12-13, register D-209) --------------------------
# Realistic data: every comment and every PR comes from rfd62794, the one
# login the install's [accounts.*] tables declare. Actors name themselves.

OWNER = "rfd62794"
TRUSTED = frozenset({OWNER})
HOLD = "needs-robert: CHANGES-NEEDED at head 7f73c6d\nheld-by: claude-reviewer"
CLEAR = f"hold-clear: superseded at {H[:12]}\ncleared-by: claude-duet-overseer"


def hold_facts(bodies, **over):
    base = dict(comment_bodies=bodies, comment_authors=[OWNER] * len(bodies),
                trusted_logins=TRUSTED, builder="devin", hold_builder="devin")
    base.update(over)
    return facts(**base)


def test_a_signed_clear_drops_a_signed_agent_hold_at_the_gate():
    assert merge_defer.defer_reason(hold_facts([HOLD, CLEAR])) is None


def test_an_unsigned_hold_is_roberts_and_survives_the_clear():
    f = hold_facts(["needs-robert: hold this one for me", CLEAR])
    assert merge_defer.defer_reason(f) == "a needs-robert: comment"


def test_the_builder_cannot_clear_a_hold_on_its_own_pr():
    for by in ("devin", "devin-tower-overseer"):      # a bare row name covers its family
        clear = f"hold-clear: superseded at {H[:12]}\ncleared-by: {by}"
        assert merge_defer.defer_reason(hold_facts([HOLD, clear])) == \
            "a needs-robert: comment", by


def test_an_unknown_builder_clears_nothing():
    f = hold_facts([HOLD, CLEAR], hold_builder=None)    # e.g. only the author fallback
    assert merge_defer.defer_reason(f) == "a needs-robert: comment"


def test_a_hold_on_an_owner_file_survives_the_clear():
    f = hold_facts([HOLD, CLEAR], files=["src/x.py", "RULES.md"])
    assert merge_defer.hold_comment(
        f.comment_bodies, authors=f.comment_authors, trusted_logins=f.trusted_logins,
        head=f.head, builder=f.hold_builder, files=f.files)
    assert merge_defer.defer_reason(f)                  # held either way


def test_gather_facts_carries_the_builder_into_the_hold_check(tmp_path):
    st = SimpleNamespace(state_dir=tmp_path, reviews=tmp_path / "r",
                         accounts={"robert": {"github": OWNER}})
    view = {"mergeable": "MERGEABLE", "isDraft": False, "baseRefName": "main",
            "files": [], "author": {"login": OWNER},
            "comments": [{"body": HOLD, "author": {"login": OWNER}},
                         {"body": CLEAR, "author": {"login": OWNER}}]}
    sm = SimpleNamespace(diff=lambda n: "", sleep=lambda s: None,
                         git=lambda *a: (0, ""))
    f = merge_defer.gather_facts(
        view, repo="AgentFlow", actor="devin-overseer", expected_base="main",
        n=857, branch="directive/demo", head=H, settings=st, seams=sm,
        slug="o/x", repo_root=tmp_path, builder="devin", hold_builder="devin")
    assert f.comment_authors[1]["login"] == OWNER and f.hold_builder == "devin"
    # the hold is gone; the gate's later checks (a review verdict) still apply
    assert merge_defer.defer_reason(f) != "a needs-robert: comment"
    f = merge_defer.gather_facts(
        view, repo="AgentFlow", actor="devin-overseer", expected_base="main",
        n=857, branch="directive/demo", head=H, settings=st, seams=sm,
        slug="o/x", repo_root=tmp_path, builder="robert")    # author fallback only
    assert merge_defer.defer_reason(f) == "a needs-robert: comment"


# --- the shared-ledger evidence path (a.7): request + result where the serving
# install is neither the requester nor the PR author -------------------------


def _ledger(records):
    return SimpleNamespace(read=lambda: [dict(r) for r in records])


@functools.cache
def _keys():
    """(state_dir, identity_root) made once per test process: `tower` and
    `devin` hold signing keys published under identity_root's docs/identity,
    the way a serving install's key is published on main."""
    from directive_queue_mcp import identity
    base = Path(tempfile.mkdtemp(prefix="ledger-sig-"))
    atexit.register(shutil.rmtree, base, True)
    state, root = base / "state", base / "repo"
    (state / "identity").mkdir(parents=True)
    for name in ("tower", "devin"):
        identity.publish(identity.init(state, name), root)
        _default_actors(root, name)
    return state, root


def _default_actors(root, name):
    """Every signing install publishes its actors list; by default just its own name."""
    (root / "docs" / "identity" / f"{name}.actors").write_text(name + "\n")


@pytest.fixture(autouse=True)
def _ledger_identity_root(monkeypatch):
    """_ledger_evidence checks result signatures against the test key
    directory, never the live checkout's docs/identity."""
    monkeypatch.setattr(verify_result_sig, "identity_root",
                        lambda seams=None: _keys()[1])


def _sign(result):
    return verify_result_sig.sign(result, SimpleNamespace(state_dir=_keys()[0]))


def _ledger_pair(rid="vr-1", repo="AgentFlow", requester="devin",
                 installer="tower", sha=H, safe=True, outcome="safe", signed=True):
    result = {"type": "result", "id": rid, "install": installer, "repo": repo,
              "sha": sha, "safe": safe, "outcome": outcome,
              "line": "safe-merge: verified abc1234 - suite -> 3 passed, 0 failed",
              "counts": {"passed": 3, "failed": 0}, "at": "2026-01-01T01:00:00+00:00"}
    return [
        {"type": "request", "id": rid, "repo": repo, "branch": "b",
         "sha": sha, "requester": requester,
         "requested_at": "2026-01-01T00:00:00+00:00"},
        _sign(result) if signed else result,
    ]


def test_a_ledger_result_is_a_verify_record_never_a_review():
    """A safe ledger result served by a non-requester install synthesizes the
    report. Its source:"ledger" companion is not a review: the gate refuses it,
    and the report passes only beside a reviewer's verdict."""
    seams = SimpleNamespace(ledger=_ledger(_ledger_pair()))
    led = merge_defer._ledger_evidence(SimpleNamespace(), seams,
                                      "AgentFlow", "b", H)
    assert led is not None
    report, verdict = led
    assert report["safe"] and report["tier"] == "ledger"
    assert {k: v for k, v in verdict.items() if k != "install_actors"} == {
        "source": "ledger", "verifier": "tower", "requester": "devin", "sha": H}
    # a test result is never the review: the ledger verdict never makes a merge eligible
    assert not review_step.merge_eligible(report, verdict)
    assert merge_defer.defer_reason(facts(report=report, verdict=verdict, builder="devin"))
    assert merge_defer.defer_reason(facts(report=report, builder="devin")) is None
    # the signing install built the head itself: its own result is not peer evidence
    assert merge_defer.defer_reason(
        facts(report=report, builder="tower")) == "verifier is the builder"
    assert merge_defer.defer_reason(facts(report=report)) == "builder unknown"

def test_ledger_evidence_from_the_builders_own_install_defers_by_actor_name():
    """The builder is an actor name (devin-tower-overseer), the verifier an install
    name (tower): the install's .actors list ties them together."""
    actors = _keys()[1] / "docs" / "identity" / "tower.actors"
    actors.write_text("tower\ndevin-tower-overseer\n")
    try:
        report, verdict = merge_defer._ledger_evidence(
            SimpleNamespace(), SimpleNamespace(ledger=_ledger(_ledger_pair())),
            "AgentFlow", "b", H)
        assert "devin-tower-overseer" in report["verifier_actors"]
        assert merge_defer.defer_reason(facts(report=report, builder="devin-tower-overseer")) \
            == "verifier is the builder"
        # an actor no install lists (a shared login, a tick) could be anyone's: defer
        assert merge_defer.defer_reason(facts(report=report, builder="claude-laptop-overseer")) \
            == "no install speaks for the builder"
    finally:
        _default_actors(_keys()[1], "tower")


def test_ledger_evidence_defers_when_several_installs_list_the_builder():
    """`devin` listed by two installs could have built on either: fail closed."""
    folder = _keys()[1] / "docs" / "identity"
    try:
        (folder / "tower.actors").write_text("tower\nshared-bot\n")
        (folder / "devin.actors").write_text("devin\nshared-bot\n")
        report, verdict = merge_defer._ledger_evidence(
            SimpleNamespace(), SimpleNamespace(ledger=_ledger(_ledger_pair())),
            "AgentFlow", "b", H)
        assert merge_defer.builder_installs("shared-bot", report["install_actors"]) \
            == ["devin", "tower"]
        assert merge_defer.defer_reason(facts(report=report, builder="shared-bot")) is not None
        # listed by two OTHER installs: still not provably independent of the verifier
        other = {**report, "verifier_actors": ["tower"],
                 "install_actors": {"tower": ["tower"], "a": ["shared-bot"],
                                    "b": ["shared-bot"]}}
        assert merge_defer.defer_reason(facts(report=other, builder="shared-bot")) \
            == "no single install speaks for the builder"
    finally:
        _default_actors(_keys()[1], "tower")
        _default_actors(_keys()[1], "devin")


def test_a_newer_result_from_the_builders_install_cannot_hide_an_older_independent_one():
    older = _ledger_pair(rid="vr-1")                                   # served by tower
    newer = _ledger_pair(rid="vr-2", requester="someone", installer="devin")
    led = merge_defer._ledger_evidence(SimpleNamespace(),
                                      SimpleNamespace(ledger=_ledger(older + newer)),
                                      "AgentFlow", "b", H, builder="devin")
    assert led is not None and led[0]["verifier"] == "tower"
    assert merge_defer.defer_reason(facts(report=led[0],
                                          builder="devin")) is None


def test_a_newer_unsigned_red_result_still_defers():
    """A signature is needed to count a result, not to defer: a died, moved,
    expired or lost run is written unsigned and must still block, as on main."""
    older = _ledger_pair(rid="vr-1")
    newer = _ledger_pair(rid="vr-2", safe=False, outcome="failed", signed=False)
    assert merge_defer._ledger_evidence(SimpleNamespace(),
                                       SimpleNamespace(ledger=_ledger(older + newer)),
                                       "AgentFlow", "b", H) is None
    # a newer SIGNED red result decides too
    red = _ledger_pair(rid="vr-3", safe=False, outcome="failed")
    assert merge_defer._ledger_evidence(SimpleNamespace(),
                                       SimpleNamespace(ledger=_ledger(older + red)),
                                       "AgentFlow", "b", H) is None
    # a newer unsigned GREEN does not count and does not hide the older signed one
    green = _ledger_pair(rid="vr-4", installer="cleanroom", signed=False)
    led = merge_defer._ledger_evidence(SimpleNamespace(),
                                      SimpleNamespace(ledger=_ledger(older + green)),
                                      "AgentFlow", "b", H)
    assert led is not None and led[1]["verifier"] == older[1]["install"]


def test_ledger_evidence_refuses_an_unsigned_result():
    """The hole (#1293 section 2.0): `install` is self-declared, so a safe
    result nobody signed is never merge evidence."""
    seams = SimpleNamespace(ledger=_ledger(_ledger_pair(signed=False)))
    assert merge_defer._ledger_evidence(
        SimpleNamespace(), seams, "AgentFlow", "b", H) is None


def test_ledger_evidence_refuses_a_result_signed_by_another_install():
    """devin signing a record that names `tower` as the verifier is the
    forgery the signature exists to stop: sigkey must equal install."""
    forged = _ledger_pair(requester="someone")
    body = {k: v for k, v in forged[1].items() if k not in ("sig", "sigkey")}
    devin_signed = _sign(dict(body, install="devin"))
    forged[1] = dict(devin_signed, install="tower")
    seams = SimpleNamespace(ledger=_ledger(forged))
    assert merge_defer._ledger_evidence(
        SimpleNamespace(), seams, "AgentFlow", "b", H) is None
    # and a re-labelled sigkey does not verify either
    forged[1] = dict(forged[1], sigkey="tower")
    assert merge_defer._ledger_evidence(
        SimpleNamespace(), seams, "AgentFlow", "b", H) is None


def test_ledger_evidence_refuses_a_tampered_signed_result():
    """A signed unsafe result edited to read safe no longer verifies."""
    pair = _ledger_pair(safe=False, outcome="not_safe")
    pair[1] = dict(pair[1], safe=True, outcome="safe")
    seams = SimpleNamespace(ledger=_ledger(pair))
    assert merge_defer._ledger_evidence(
        SimpleNamespace(), seams, "AgentFlow", "b", H) is None


def test_ledger_evidence_refuses_an_install_with_no_published_key():
    """A name with no key under docs/identity cannot be verified: closed."""
    pair = _ledger_pair()
    body = {k: v for k, v in pair[1].items() if k not in ("sig", "sigkey")}
    pair[1] = dict(body, install="ghost", sig=pair[1]["sig"], sigkey="ghost")
    seams = SimpleNamespace(ledger=_ledger(pair))
    assert merge_defer._ledger_evidence(
        SimpleNamespace(), seams, "AgentFlow", "b", H) is None


def test_ledger_evidence_rejects_a_self_answered_request():
    """verifier == requester is the author verifying their own ask - not the
    non-author property the gate wants."""
    seams = SimpleNamespace(ledger=_ledger(
        _ledger_pair(requester="tower", installer="tower")))
    assert merge_defer._ledger_evidence(
        SimpleNamespace(), seams, "AgentFlow", "b", H) is None


def test_ledger_evidence_rejects_an_author_served_result():
    """The PR author's own install serving the request is no better than the
    requester doing it - verifier == gh pr author fails closed too."""
    seams = SimpleNamespace(ledger=_ledger(_ledger_pair()))
    assert merge_defer._ledger_evidence(
        SimpleNamespace(), seams, "AgentFlow", "b", H,
        author="tower") is None


def test_ledger_evidence_newest_matching_result_wins_and_must_be_safe():
    """The fold walks newest-first: a newer unsafe/moved result for the same
    head answers None even when an older safe one exists - and a non-safe
    newest result never falls through to the safe one."""
    records = (_ledger_pair(rid="vr-old")
               + _ledger_pair(rid="vr-new", safe=False, outcome="not_safe"))
    seams = SimpleNamespace(ledger=_ledger(records))
    assert merge_defer._ledger_evidence(
        SimpleNamespace(), seams, "AgentFlow", "b", H) is None
    # And a lone unsafe result is just as closed.
    seams = SimpleNamespace(ledger=_ledger(
        _ledger_pair(safe=False, outcome="moved")))
    assert merge_defer._ledger_evidence(
        SimpleNamespace(), seams, "AgentFlow", "b", H) is None


def test_ledger_evidence_binds_the_result_sha_to_the_head():
    """A result recorded against a different sha is not evidence for this
    head; an abbreviated recorded sha still prefix-matches."""
    seams = SimpleNamespace(ledger=_ledger(
        _ledger_pair(sha="b" * 40)))
    assert merge_defer._ledger_evidence(
        SimpleNamespace(), seams, "AgentFlow", "b", H) is None
    seams = SimpleNamespace(ledger=_ledger(_ledger_pair(sha=H[:12])))
    assert merge_defer._ledger_evidence(
        SimpleNamespace(), seams, "AgentFlow", "b", H) is not None


def test_gather_facts_reads_a_ledger_result_into_report_and_verdict(tmp_path):
    """End to end: no stored report on this install, but the shared ledger's
    request+result pair supplies it (the draft-PR shape a.7 exists for). The
    PR still defers until a reviewer's verdict is on record."""
    st = SimpleNamespace(state_dir=tmp_path, reviews=tmp_path / "r")
    view = {"mergeable": "MERGEABLE", "isDraft": False, "baseRefName": "main",
            "author": {"login": "pr-author"},
            "files": [], "comments": []}
    sm = SimpleNamespace(diff=lambda n: "", sleep=lambda s: None,
                         git=lambda *a: (0, ""),
                         ledger=_ledger(_ledger_pair()))
    facts_ = merge_defer.gather_facts(
        view, repo="AgentFlow", actor="devin-overseer",
        expected_base="main", n=9, branch="b", head=H, settings=st,
        seams=sm, slug="o/x", repo_root=tmp_path, builder="devin")
    assert facts_.report["tier"] == "ledger" and facts_.verdict is None
    assert "no stored review verdict" in merge_defer.defer_reason(facts_)
    # with a reviewer's verdict on record the ledger report passes the builder checks
    assert merge_defer.defer_reason(
        dataclasses.replace(facts_, verdict={"verdict": "MERGE", "sha": H})) is None


def test_gather_facts_drops_ledger_evidence_from_the_pr_author(tmp_path):
    """When the serving install IS the PR author (gh pr view's author.login),
    the synthesized evidence is refused and the PR defers on the missing
    stored report - the non-author property holds end to end."""
    st = SimpleNamespace(state_dir=tmp_path, reviews=tmp_path / "r")
    view = {"mergeable": "MERGEABLE", "isDraft": False, "baseRefName": "main",
            "author": {"login": "tower"},
            "files": [], "comments": []}
    sm = SimpleNamespace(diff=lambda n: "", sleep=lambda s: None,
                         git=lambda *a: (0, ""),
                         ledger=_ledger(_ledger_pair()))
    facts_ = merge_defer.gather_facts(
        view, repo="AgentFlow", actor="devin-overseer",
        expected_base="main", n=9, branch="b", head=H, settings=st,
        seams=sm, slug="o/x", repo_root=tmp_path)
    assert facts_.report is None and facts_.verdict is None
    assert merge_defer.defer_reason(facts_) is not None


# --- WP3: local-verify evidence + builder/verifier separation ----------------

_LOCAL_REPORT = {"sha": H, "safe": True, "tier": "local-verify",
                 "verifier": "devin", "line": "local verify by devin @ aaaaaaaaaaaa",
                 "reasons": []}
_LOCAL_VERDICT = {"source": "independent-verify", "login": "devin", "sha": H}


def _local_facts(**over):
    base = dict(GOOD, report=dict(_LOCAL_REPORT), verified_sha=H,
                builder="builder-x")
    base.update(over)
    return facts(**base)


def test_local_verify_evidence_by_another_actor_defers_nothing():
    assert merge_defer.defer_reason(_local_facts()) is None


def test_local_verify_evidence_by_the_builder_defers():
    reason = merge_defer.defer_reason(_local_facts(builder="devin"))
    assert "verifier is the builder" in reason


def test_local_verify_evidence_without_a_builder_defers():
    assert "builder unknown" in merge_defer.defer_reason(_local_facts(builder=None))


def test_local_verify_evidence_without_a_verifier_defers():
    report = dict(_LOCAL_REPORT, verifier="")
    reason = merge_defer.defer_reason(_local_facts(report=report))
    assert "no verifier identity" in reason


def test_a_local_verify_verdict_is_never_merge_eligible():
    report = {"safe": True, "sha": H}
    assert review_step.merge_eligible(report, dict(_LOCAL_VERDICT)) is False
    assert review_step.merge_eligible(
        report, dict(_LOCAL_VERDICT, verdict="MERGE")) is False
    assert merge_defer.defer_reason(_local_facts(verdict=dict(_LOCAL_VERDICT)))


def test_gather_facts_reads_local_verify_evidence_for_the_head(tmp_path):
    """A sha-keyed `agentflow verify` record stands in when the lane store and
    peer comments both came up empty - tier local-verify and the install's
    `by` as verifier. It is no review: the PR defers until one is on record."""
    from agentflow_loop import evidence as evidence_mod
    sd = tmp_path / "state"
    (sd / "evidence").mkdir(parents=True)
    (sd / "evidence" / f"Agents__{H[:12]}.json").write_text(json.dumps({
        "repo": "Agents", "branch": "b", "head": H, "base": "b" * 40,
        "merged_tree": "t" * 40, "by": "devin", "lint": None,
        "scope": "full", "at": "2026-11-09T15:00:00+00:00",
        "suite": {"passed": 9, "failed": 0, "cmd": "uv run pytest"}}),
        encoding="utf-8")
    st = SimpleNamespace(state_dir=sd, reviews=tmp_path / "r", accounts={})
    view = {"mergeable": "MERGEABLE", "isDraft": False, "baseRefName": "main",
            "files": [], "comments": []}
    sm = SimpleNamespace(diff=lambda n: "", sleep=lambda s: None,
                         git=lambda *a: (0, ""))
    facts_ = merge_defer.gather_facts(
        view, repo="Agents", actor="devin-overseer", expected_base="main",
        n=1, branch="b", head=H, settings=st, seams=sm, slug="o/x",
        repo_root=tmp_path, builder="other-actor")
    assert facts_.report["tier"] == "local-verify"
    assert facts_.report["verifier"] == "devin"
    assert facts_.report["verifier_account"] == "devin"
    assert facts_.verdict is None
    assert "no stored review verdict" in merge_defer.defer_reason(facts_)
    assert merge_defer.defer_reason(
        dataclasses.replace(facts_, verdict={"verdict": "MERGE", "sha": H})) is None


def test_builder_of_reads_the_rows_review_actor_and_the_pr_author():
    from agentflow_loop import merge_builder
    log = ["- 2026-11-09 15:07 · devin · In progress → Review — ready",
           "- 2026-11-09 16:00 · devin-overseer (delegated) · Queued → Approved"]
    assert merge_builder.builder_of({"author": {"login": "x"}}, log, None) == "devin"
    st = SimpleNamespace(accounts={"claude": {"github": "tower-gh"}})
    assert merge_builder.builder_of({"author": {"login": "tower-gh"}}, [], st) \
        == "claude"
    assert merge_builder.builder_of({"author": {"login": "unknown"}}, [], st) \
        == "unknown"
    assert merge_builder.builder_of({}, [], st) is None


# --- local-verify evidence must be positively clean ---------------------------

_CLEAN_SUITE = {"passed": 9, "failed": 0, "skipped": 0, "cmd": "uv run pytest"}
_UNCLEAN = [
    ("timed out", {"timed_out": True}),
    ("verify error", {"verify_error": "boom"}),
    ("a non-zero exit code", {"suite_exit": 1}),
    ("skipped tests", {"skipped": 2}),
    ("failed missing", {"failed": None}),
    ("an integrity finding", {"integrity": ["unsigned commit"]}),
    ("errors", {"error": 3}),
]


def _local_verify_report(tmp_path, suite, merged_tree="t" * 40):
    _reviewed(tmp_path / "r", "Agents")
    sd = tmp_path / "state"
    (sd / "evidence").mkdir(parents=True, exist_ok=True)
    (sd / "evidence" / f"Agents__{H[:12]}.json").write_text(json.dumps({
        "repo": "Agents", "branch": "b", "head": H, "base": "b" * 40,
        "merged_tree": merged_tree, "by": "devin", "lint": None,
        "scope": "full", "at": "2026-11-09T15:00:00+00:00",
        "suite": suite}), encoding="utf-8")
    st = SimpleNamespace(state_dir=sd, reviews=tmp_path / "r", accounts={})
    view = {"mergeable": "MERGEABLE", "isDraft": False, "baseRefName": "main",
            "files": [], "comments": []}
    sm = SimpleNamespace(diff=lambda n, slug=None: "", sleep=lambda s: None,
                         git=lambda *a: (0, ""))
    return merge_defer.gather_facts(
        view, repo="Agents", actor="devin-overseer", expected_base="main",
        n=1, branch="b", head=H, settings=st, seams=sm, slug="o/x",
        repo_root=tmp_path, builder="other-actor")


@pytest.mark.parametrize("label,over", _UNCLEAN, ids=[r[0] for r in _UNCLEAN])
def test_unclean_local_verify_evidence_is_not_safe_and_defers(tmp_path, label, over):
    suite = {**_CLEAN_SUITE, **over}
    facts_ = _local_verify_report(tmp_path, suite)
    assert facts_.report["safe"] is False, label
    assert merge_defer.defer_reason(facts_), label


def test_local_verify_evidence_with_no_merged_tree_is_not_safe(tmp_path):
    facts_ = _local_verify_report(tmp_path, dict(_CLEAN_SUITE), merged_tree="")
    assert facts_.report["safe"] is False
    assert merge_defer.defer_reason(facts_)


def test_clean_local_verify_evidence_is_safe(tmp_path):
    facts_ = _local_verify_report(tmp_path, dict(_CLEAN_SUITE))
    assert facts_.report["safe"] is True
    assert merge_defer.defer_reason(facts_) is None


# --- one head, two unsigned records: a narrow order rule (2026-12-03, #1145) ------


def _lane(tmp_path, outcome, at, *, safe=None, integrity=(), merged_tree="t" * 40):
    from agentflow_loop import verify_reports
    sd = tmp_path / "state"
    payload = {"repo": "Agents", "branch": "b", "sha": H, "outcome": outcome,
               "safe": (outcome == "safe") if safe is None else safe,
               "line": f"lane {outcome}", "tier": "full", "verifier": "lane",
               "counts": {}, "reasons": [f"integrity: {f}" for f in integrity],
               "conflicts": [], "new_failures": [], "integrity": list(integrity),
               "merged_tree": merged_tree, "checked_at": at}
    verify_reports.save_report(sd, "Agents", "b", H, payload)


def _local(tmp_path, at, suite=None, merged_tree="t" * 40, head=H):
    """The local record, then gather_facts over both (a review on record)."""
    _reviewed(tmp_path / "r", "Agents")
    sd = tmp_path / "state"
    (sd / "evidence").mkdir(parents=True, exist_ok=True)
    (sd / "evidence" / f"Agents__{H[:12]}.json").write_text(json.dumps({
        "repo": "Agents", "branch": "b", "head": head, "base": "b" * 40,
        "merged_tree": merged_tree, "by": "devin", "lint": None,
        "scope": "full", "at": at,
        "suite": dict(_CLEAN_SUITE) if suite is None else suite}), encoding="utf-8")
    st = SimpleNamespace(state_dir=sd, reviews=tmp_path / "r", accounts={})
    view = {"mergeable": "MERGEABLE", "isDraft": False, "baseRefName": "main",
            "files": [], "comments": []}
    sm = SimpleNamespace(diff=lambda n, slug=None: "", sleep=lambda s: None,
                         git=lambda *a: (0, ""))
    return merge_defer.gather_facts(
        view, repo="Agents", actor="devin-overseer", expected_base="main",
        n=1, branch="b", head=H, settings=st, seams=sm, slug="o/x",
        repo_root=tmp_path, builder="other-actor")


OLD, NEW = "2026-11-29T10:00:00+00:00", "2026-11-30T16:00:00+00:00"
INTEGRITY = ["removed tests in tests/test_a.py: test_one, test_two"]


@pytest.mark.parametrize("outcome", ["inconclusive", "queue-timeout",
                                     "resource-kill", "verify-error"])
def test_d_an_older_lane_timeout_never_blocks_a_newer_green_local_verify(tmp_path, outcome):
    """(d) #1145: local scoped verify 261/0 green, the gate still deferred on an
    old lane timeout - the conclusive verdict wins."""
    _lane(tmp_path, outcome, OLD)
    facts_ = _local(tmp_path, NEW)
    assert facts_.report["tier"] == "local-verify" and facts_.report["safe"] is True
    assert merge_defer.defer_reason(facts_) is None


def test_an_inconclusive_lane_report_loses_even_to_an_older_conclusive_verify(tmp_path):
    _lane(tmp_path, "inconclusive", NEW)
    facts_ = _local(tmp_path, OLD)
    assert facts_.report["tier"] == "local-verify" and facts_.report["safe"] is True


def test_an_inconclusive_local_verify_never_outranks_the_lane(tmp_path):
    _lane(tmp_path, "not_safe", OLD)
    facts_ = _local(tmp_path, NEW, suite={**_CLEAN_SUITE, "timed_out": True})
    assert facts_.report["line"] == "lane not_safe"
    assert merge_defer.defer_reason(facts_)


@pytest.mark.parametrize("merged_tree", ["t" * 40, "a" * 40, ""])
@pytest.mark.parametrize("outcome", ["not_safe", "conflict"])
def test_c_a_failed_lane_report_is_never_lifted_by_a_local_record(tmp_path, outcome,
                                                                  merged_tree):
    """(c) A hand-written evidence file copying the lane's merged tree, stamped
    newer, with a clean suite, must not lift a real lane failure. Only a newer
    LANE report (which replaces the stored one) can."""
    _lane(tmp_path, outcome, OLD)
    facts_ = _local(tmp_path, NEW, merged_tree=merged_tree)
    assert facts_.report["line"] == f"lane {outcome}"
    assert merge_defer.defer_reason(facts_)


@pytest.mark.parametrize("flag", ["queue_timeout", "resource_kill", "verify_error"])
@pytest.mark.parametrize("outcome", ["conflict", "not_safe"])
def test_a_failed_outcome_with_a_timeout_flag_is_still_a_failure_no_local_record_lifts(
        tmp_path, outcome, flag):
    """outcome_of gives conflict priority over the flags: a conflict report that
    also carries queue_timeout must not read as inconclusive."""
    from agentflow_loop import merge_report_order as order
    from agentflow_loop import verify_reports
    _lane(tmp_path, outcome, OLD)
    path = verify_reports.report_path(tmp_path / "state", "Agents", "b", H)
    rec = json.loads(path.read_text(encoding="utf-8"))
    rec[flag] = True if flag != "verify_error" else "boom"
    path.write_text(json.dumps(rec), encoding="utf-8")
    assert order.lane_kind(rec) == "failed"
    facts_ = _local(tmp_path, NEW)
    assert facts_.report["line"] == f"lane {outcome}"
    assert merge_defer.defer_reason(facts_)


def test_a_failed_lane_report_still_blocks_an_older_green(tmp_path):
    _lane(tmp_path, "not_safe", NEW)
    facts_ = _local(tmp_path, OLD)
    assert facts_.report["line"] == "lane not_safe"
    assert merge_defer.defer_reason(facts_)


def test_a_green_lane_report_yields_only_to_a_newer_conclusive_failure(tmp_path):
    _lane(tmp_path, "safe", OLD)
    facts_ = _local(tmp_path, NEW, suite={**_CLEAN_SUITE, "failed": 3})
    assert facts_.report["tier"] == "local-verify" and facts_.report["safe"] is False
    assert merge_defer.defer_reason(facts_)


def test_a_green_lane_report_stands_over_an_older_failure(tmp_path):
    _lane(tmp_path, "safe", NEW)
    facts_ = _local(tmp_path, OLD, suite={**_CLEAN_SUITE, "failed": 3})
    assert facts_.report["line"] == "lane safe" and facts_.report["safe"] is True


def test_a_lane_report_with_integrity_findings_holds_against_a_newer_clean_local(tmp_path):
    """(a) #1265: the lane said not_safe on removed tests; a newer clean local
    run on the same tree must not wash the findings away."""
    _lane(tmp_path, "not_safe", OLD, integrity=INTEGRITY)
    facts_ = _local(tmp_path, NEW)
    assert facts_.report["line"] == "lane not_safe"
    assert facts_.report["integrity"] == INTEGRITY
    assert merge_defer.defer_reason(facts_)


@pytest.mark.parametrize("local_at", [OLD, NEW])
@pytest.mark.parametrize("lane_outcome", ["safe", "inconclusive"])
def test_b_a_local_record_with_integrity_findings_holds_whatever_the_age(
        tmp_path, local_at, lane_outcome):
    """(b) A local run whose only failure was integrity (record_verify now stores
    it) holds the merge against a green - or timed-out - lane report, older or newer."""
    _lane(tmp_path, lane_outcome, NEW if local_at == OLD else OLD)
    facts_ = _local(tmp_path, local_at, suite={**_CLEAN_SUITE, "integrity": INTEGRITY})
    assert facts_.report["tier"] == "local-verify" and facts_.report["safe"] is False
    assert facts_.report["integrity"] == INTEGRITY
    assert facts_.report["reasons"] == [f"integrity: {INTEGRITY[0]}"]
    assert merge_defer.defer_reason(facts_)


def test_a_local_record_with_integrity_findings_and_no_lane_report_is_not_safe(tmp_path):
    facts_ = _local(tmp_path, NEW, suite={**_CLEAN_SUITE, "integrity": INTEGRITY})
    assert facts_.report["safe"] is False and facts_.report["integrity"] == INTEGRITY
    assert merge_defer.defer_reason(facts_)


def test_e_a_local_record_stamped_in_the_future_is_rejected(tmp_path):
    from datetime import datetime, timedelta, timezone
    future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(timespec="seconds")
    _lane(tmp_path, "inconclusive", OLD)
    facts_ = _local(tmp_path, future)
    assert facts_.report["line"] == "lane inconclusive"       # the forged record is not read
    assert "evidence-timestamp" in facts_.lookup_errors
    assert merge_defer.defer_reason(facts_)
    # and with no lane report at all it supplies nothing
    only = _local(tmp_path / "solo", future)
    assert only.report is None and "evidence-timestamp" in only.lookup_errors
    assert merge_defer.defer_reason(only)


def test_e_a_lane_report_stamped_in_the_future_is_rejected(tmp_path):
    from datetime import datetime, timedelta, timezone
    future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(timespec="seconds")
    _lane(tmp_path, "safe", future)
    facts_ = _local(tmp_path, OLD)
    assert "report-timestamp" in facts_.lookup_errors
    assert facts_.report["tier"] == "local-verify"            # not the forged lane report
    assert merge_defer.defer_reason(facts_)                    # a lookup failure defers


def test_a_small_clock_skew_is_tolerated(tmp_path):
    from datetime import datetime, timedelta, timezone
    from agentflow_loop import merge_report_order as order
    now = datetime.now(timezone.utc)
    assert not order.in_future((now + timedelta(minutes=2)).isoformat())
    assert order.in_future((now + timedelta(minutes=10)).isoformat())
    assert not order.in_future("garbage") and not order.in_future(None)


def test_f_evidence_read_refuses_a_record_whose_inner_head_differs(tmp_path):
    """(f) The file NAME keys a record; a renamed or hand-copied file naming
    another commit must not vouch for this one."""
    from agentflow_loop import evidence as evidence_mod
    sd = tmp_path / "state"
    (sd / "evidence").mkdir(parents=True)
    body = {"repo": "Agents", "branch": "b", "head": "e" * 40, "base": "b" * 40,
            "merged_tree": "t" * 40, "by": "devin", "lint": None, "scope": "full",
            "at": OLD, "suite": dict(_CLEAN_SUITE)}
    (sd / "evidence" / f"Agents__{H[:12]}.json").write_text(json.dumps(body), encoding="utf-8")
    assert evidence_mod.read("Agents", H, sd) is None
    body["head"] = H
    (sd / "evidence" / f"Agents__{H[:12]}.json").write_text(json.dumps(body), encoding="utf-8")
    assert evidence_mod.read("Agents", H, sd).head == H
    assert evidence_mod.read("Agents", H[:12], sd).head == H     # a head_ref's short form
    assert not evidence_mod.same_head("", H) and not evidence_mod.same_head(H, "abc")


def test_record_verify_stores_the_integrity_findings(tmp_path):
    from agentflow_loop import evidence as evidence_mod
    rep = SimpleNamespace(
        head=H, base_sha="b" * 40, branch="b", merged_tree="t" * 40,
        counts={"passed": 9, "failed": 0, "skipped": 0}, suite_cmd="uv run pytest",
        suite_exit=None, suite_seconds=None, suite_workers=None, suite_priority=None,
        cached=None, integrity=list(INTEGRITY))
    git = lambda repo, *a: (0, "a.py" if a[0] == "diff" else "")             # noqa: E731
    import agentflow_loop.verify_failure_evidence as vfe
    vfe_fields, vfe.evidence_fields = vfe.evidence_fields, lambda r: {}
    try:
        path = evidence_mod.record_verify(tmp_path, rep, git, tmp_path / "state")
    finally:
        vfe.evidence_fields = vfe_fields
    assert path
    ev = evidence_mod.read(tmp_path.name, H, tmp_path / "state")
    assert ev.suite["integrity"] == INTEGRITY
    assert not evidence_mod.suite_is_clean(ev.suite, ev.merged_tree)


def test_report_order_kinds_fail_closed():
    from agentflow_loop import merge_report_order as order
    assert order.lane_kind({"outcome": "weird", "safe": True}) == "failed"
    assert order.lane_kind({"safe": True}) == "safe"
    assert order.lane_kind({"safe": False}) == "failed"
    assert order.lane_kind({"outcome": "safe", "safe": False}) == "failed"
    assert order.lane_kind({"outcome": "safe", "safe": True, "integrity": ["x"]}) == "failed"
    assert order.lane_kind({"outcome": "not_safe", "queue_timeout": True}) == "failed"
    assert order.lane_kind({"queue_timeout": True}) == "inconclusive"
    # an unreadable stamp is never "newer"
    assert order._newer("garbage", OLD) is False and order._newer(NEW, None) is False


def test_gather_facts_reads_the_diff_of_the_resolved_slug(tmp_path):
    """A slug-sensitive diff seam: only the resolved fork's diff holds a
    secrets-looking line, so the scan must be handed that slug."""
    seen = []

    def diff(n, slug=None):
        seen.append(slug)
        # Assembled from two parts so this test's own source does not hold a
        # secrets-looking added line the merge gate's scan would defer on.
        return ("diff --git a/x.py b/x.py\n+pass" "word = 'x'\n"
                if slug == "right/fork" else "")
    view = {"mergeable": "MERGEABLE", "isDraft": False, "baseRefName": "main",
            "files": [], "comments": []}
    sm = SimpleNamespace(diff=diff, sleep=lambda s: None,
                         git=lambda *a: (0, ""))
    facts_ = merge_defer.gather_facts(
        view, repo="Agents", actor="devin-overseer", expected_base="main",
        n=1, branch="b", head=H, settings=None, seams=sm, slug="right/fork",
        repo_root=tmp_path, builder="other-actor")
    assert seen == ["right/fork"]
    assert "password" in facts_.diff
    assert merge_defer._secret_diff(facts_.diff)


def test_ledger_tier_defers_when_a_signing_install_publishes_no_actors_list():
    """devin signs but lists no actors: it could speak for any name, so nothing is known."""
    folder = _keys()[1] / "docs" / "identity"
    (folder / "devin.actors").unlink()
    try:
        report, verdict = merge_defer._ledger_evidence(
            SimpleNamespace(), SimpleNamespace(ledger=_ledger(_ledger_pair())),
            "AgentFlow", "b", H)
        assert report["install_actors"] == {}
        assert merge_defer.defer_reason(facts(report=report, builder="devin")) \
            == "no install speaks for the builder"
    finally:
        _default_actors(_keys()[1], "devin")


def test_a_newer_red_result_from_the_builders_install_still_decides():
    older = _ledger_pair(rid="vr-1")                                   # tower, green
    red = _ledger_pair(rid="vr-2", requester="someone", installer="devin",
                       safe=False, outcome="failed")
    assert merge_defer._ledger_evidence(SimpleNamespace(),
                                       SimpleNamespace(ledger=_ledger(older + red)),
                                       "AgentFlow", "b", H, builder="devin") is None


def test_a_ledger_verdict_beside_a_lane_report_never_stands_in_for_the_review():
    """A stored lane report with no review verdict cannot borrow the ledger's verdict:
    a test result is never the review, whoever the builder is."""
    report, verdict = merge_defer._ledger_evidence(
        SimpleNamespace(), SimpleNamespace(ledger=_ledger(_ledger_pair())),
        "AgentFlow", "b", H)
    lane = {**report, "tier": "lane"}
    for builder in ("tower", "devin"):
        assert merge_defer.defer_reason(facts(report=lane, verdict=verdict,
                                              builder=builder)) \
            == "the review verdict does not make this merge eligible"


def test_no_ledger_result_counts_when_the_builders_install_is_unknowable():
    folder = _keys()[1] / "docs" / "identity"
    (folder / "devin.actors").unlink()
    try:
        assert merge_defer._ledger_evidence(
            SimpleNamespace(), SimpleNamespace(ledger=_ledger(_ledger_pair())),
            "AgentFlow", "b", H, builder="tower") is None
    finally:
        _default_actors(_keys()[1], "devin")


def test_a_peer_comment_from_the_builders_own_login_defers_through_the_account_map(tmp_path):
    """No queue row: builder_of maps the PR author's login (tower-gh) to its account
    (tower). The same login's safe-merge comment must not count as peer evidence."""
    st = SimpleNamespace(state_dir=tmp_path, reviews=tmp_path / "r",
                         accounts={"tower": {"github": "tower-gh"}})
    body = f"safe-merge: verified {H[:12]} - suite -> 1 passed, 0 failed"
    view = {"mergeable": "MERGEABLE", "isDraft": False, "baseRefName": "main",
            "author": {"login": "tower-gh"}, "files": [],
            "comments": [{"body": body, "author": {"login": "tower-gh"},
                          "createdAt": "2026-01-01T00:00:00Z"}]}
    sm = SimpleNamespace(diff=lambda n: "", sleep=lambda s: None,
                         git=lambda *a: (0, ""), ledger=_ledger([]))
    f = merge_defer.gather_facts(
        view, repo="AgentFlow", actor="devin-overseer", expected_base="main", n=9,
        branch="b", head=H, settings=st, seams=sm, slug="o/x", repo_root=tmp_path,
        builder="tower")
    assert f.report is not None and f.report["verifier_account"] == "tower"
    assert "no stored review verdict" in merge_defer.defer_reason(f)
    # even with a reviewer's verdict on record, the builder's own test result is
    # not peer evidence
    assert merge_defer.defer_reason(dataclasses.replace(
        f, verdict={"verdict": "MERGE", "sha": H})).startswith("verifier is the builder")


# --- Verify_Cloud_Lane P2: ledger-cloud report-only + safe_merge item 3a --------


def _cloud_setup(tmp_path):
    from tests_loop.test_verify_cloud_evidence import (
        BASE, CLEAN_TREE, HEAD, SKIP_LIST, _claim, _fake_git, _req, _res,
        _settings,
    )
    st = _settings(tmp_path)
    st.reviews = str(tmp_path / "reviews")
    tree = {**CLEAN_TREE, "docs/verify/linux_platform_skips.txt": SKIP_LIST}
    git_base = _fake_git(tree)

    def git(repo, *a):
        if a[:3] == ("rev-parse", "--verify", "-q"):
            return 0, BASE + "\n"
        return git_base(repo, *a)

    records = [_req(id="vr-c1"), _claim(id="vr-c1"), _res(id="vr-c1")]
    return st, records, git, HEAD, BASE


def test_ledger_evidence_cloud_returns_report_only_with_no_verdict(tmp_path):
    from pathlib import Path
    st, records, git, head, _base = _cloud_setup(tmp_path)
    view = {"mergeable": "MERGEABLE", "isDraft": False, "baseRefName": "main",
            "author": {"login": "devin-gh"},
            "files": [{"path": "packages/loop/agentflow_loop/clean_mod.py"}],
            "comments": []}
    sm = SimpleNamespace(
        diff=lambda n, slug=None: "diff --git a/clean_mod.py b/clean_mod.py\n+x = 1\n",
        git=git, ledger=_ledger(records))
    f = merge_defer.gather_facts(
        view, repo="AgentFlow", actor="devin-overseer", expected_base="main",
        n=12, branch="feat/clean", head=head, settings=st, seams=sm,
        slug="o/AgentFlow", repo_root=tmp_path, builder="devin")
    assert f.report is not None and f.report["tier"] == "ledger-cloud"
    assert "merged_tree" not in f.report
    assert "tier=full linux-cloud" in f.report["line"]
    assert f.verdict is None
    # Without a real stored review verdict, defer_reason STILL refuses.
    assert merge_defer.defer_reason(f) == "no stored review verdict for this head"

    # With a real review verdict stored, defer_reason passes.
    review_step.save_verdict(Path(st.reviews), "AgentFlow", "feat/clean", head,
                             {"verdict": "MERGE", "removed_tests": [], "findings": []})
    f2 = merge_defer.gather_facts(
        view, repo="AgentFlow", actor="devin-overseer", expected_base="main",
        n=12, branch="feat/clean", head=head, settings=st, seams=sm,
        slug="o/AgentFlow", repo_root=tmp_path, builder="devin")
    assert f2.report["tier"] == "ledger-cloud"
    assert f2.verdict == {"verdict": "MERGE", "removed_tests": [], "findings": []}
    assert merge_defer.defer_reason(f2) is None


def test_safe_merge_consumes_ledger_cloud_and_trips_breaker_on_red_post_merge(tmp_path):
    from pathlib import Path
    from agentflow_loop import safe_merge, verify_cloud_audit
    st, records, git_cloud, head, base_sha = _cloud_setup(tmp_path)
    repo_root = tmp_path / "AgentFlow"
    repo_root.mkdir()
    review_step.save_verdict(Path(st.reviews), "AgentFlow", "feat/clean", head,
                             {"verdict": "MERGE", "removed_tests": [], "findings": []})
    view = {"number": 12, "title": "Clean PR", "headRefName": "feat/clean",
            "headRefOid": head, "baseRefName": "main", "isDraft": False,
            "mergeable": "MERGEABLE", "author": {"login": "devin-gh"},
            "body": "", "comments": [],
            "files": [{"path": "packages/loop/agentflow_loop/clean_mod.py"}]}
    verify_calls = []
    sent = []

    def fake_git(repo, *a):
        if a[:2] == ("remote", "-v"):
            return 0, "origin\thttps://github.com/o/AgentFlow.git (fetch)\n"
        if a[:1] == ("remote",):
            return 0, "origin\n"
        if a[:1] == ("ls-remote",):
            sha = base_sha if a[-1] == "refs/heads/main" else head
            return 0, f"{sha}\t{a[-1]}\n"
        if a[:3] == ("rev-parse", "--verify", "-q"):
            return 0, base_sha + "\n"
        return git_cloud(repo, *a)

    def fake_verify(branch, base, remote="origin"):
        verify_calls.append((branch, base))
        return SimpleNamespace(safe=False, head=base_sha, base_sha=base_sha,
                               reasons=["1 failed on post-merge"], line="",
                               merged_tree="")

    sm = SimpleNamespace(
        gh=lambda *a: json.dumps(view) if a[:2] == ("pr", "view") else "",
        git=fake_git,
        diff=lambda n, slug=None: "diff --git a/clean_mod.py b/clean_mod.py\n+x = 1\n",
        verify=fake_verify,
        mirror=lambda *a: (0, ""),
        directive_status=lambda b: None,
        canonical_remote=lambda: "origin",
        ledger=_ledger(records),
        mail=lambda *a: sent.append(a),
    )
    outs = safe_merge.merge(repo_root, ["12"], base="main", apply=True,
                            slug="o/AgentFlow", settings=st, seams=sm,
                            actor="devin-overseer")
    # Pre-merge suite was NOT run (cloud evidence satisfied it); ONLY post-merge ran!
    assert verify_calls == [("main", "main")]
    assert [o.action for o in outs] == ["merged", "not safe"]
    assert (Path(st.state_dir) / verify_cloud_audit.BREAKER_FILE).is_file()
    assert sent and "red post-merge" in sent[0][2]



import pytest  # noqa: E402


@pytest.mark.parametrize("platform", [None, "win32", "linux"])
def test_cloud_peer_result_always_routes_through_accept(tmp_path, monkeypatch, platform):
    """A configured cloud peer's result must go through accept() whatever
    platform it self-reports (missing / win32 / linux); never the legacy path
    that synthesizes a verdict without the cloud checks."""
    from agentflow_loop import verify_cloud_evidence
    from tests_loop.test_verify_cloud_evidence import _settings
    st = _settings(tmp_path)
    recs = _ledger_pair(installer="claude-cloud")
    if platform is not None:
        recs[1]["platform"] = platform
    calls = []
    monkeypatch.setattr(verify_cloud_evidence, "accept",
                        lambda *a, **k: (calls.append(a) or (False, "stub")))
    led = merge_defer._ledger_evidence(st, SimpleNamespace(ledger=_ledger(recs)),
                                       "AgentFlow", "b", H)
    assert len(calls) == 1
    assert led is None          # refused by accept(); the legacy path would return a report


@pytest.mark.parametrize("spelling", ["Claude-Cloud", " claude-cloud ", "CLAUDE-CLOUD"])
def test_near_miss_cloud_peer_spelling_reaches_accept_not_the_legacy_path(
        tmp_path, monkeypatch, spelling):
    from agentflow_loop import verify_cloud_evidence
    from tests_loop.test_verify_cloud_evidence import _settings
    st = _settings(tmp_path)
    recs = _ledger_pair(installer=spelling)
    calls = []
    monkeypatch.setattr(verify_cloud_evidence, "accept",
                        lambda *a, **k: (calls.append(a) or (False, "stub")))
    led = merge_defer._ledger_evidence(st, SimpleNamespace(ledger=_ledger(recs)),
                                       "AgentFlow", "b", H)
    assert len(calls) == 1 and led is None


def test_non_cloud_peer_without_platform_still_takes_legacy_path(tmp_path, monkeypatch):
    from agentflow_loop import verify_cloud_evidence
    from tests_loop.test_verify_cloud_evidence import _settings
    monkeypatch.setattr(verify_cloud_evidence, "accept",
                        lambda *a, **k: pytest.fail("accept must not be called"))
    led = merge_defer._ledger_evidence(
        _settings(tmp_path), SimpleNamespace(ledger=_ledger(_ledger_pair())),
        "AgentFlow", "b", H)
    assert led is not None and led[0]["tier"] == "ledger"
