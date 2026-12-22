"""The outbound Message contract: render shape per category, the deliver() fallback
ladder for legacy notify callables, and the decisions title fallback chain.
"""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import decisions, messages
from agentflow_loop.decisions import Decision
from agentflow_loop.messages import Action, Message, render


def test_action_carries_the_reply_verbs():
    msg = Message(sender="Tower", category="action", what="2 waiting on you",
                  affects="1. Fix the thing (R)", reply="retry N, drop N, ? N")
    text = render(msg)
    lines = text.splitlines()
    assert lines[0] == "Tower — 2 waiting on you"
    assert "1. Fix the thing (R)" in text
    assert lines[-1] == "retry N, drop N, ? N"


def test_alert_names_the_impact_and_the_fix():
    msg = Message(sender="Laptop", category="alert", what="gateway is down",
                  affects="nothing answers on 127.0.0.1:18789 - it is unreachable",
                  reply="the fix is the server behind the port")
    text = render(msg)
    assert text.startswith("Laptop — ")
    assert "unreachable" in text and text.endswith("the server behind the port")


def test_fyi_ends_no_action_needed_by_default():
    msg = Message(sender="Tower", category="fyi", what="Claude is back",
                  affects="unattended work resumes")
    assert render(msg).endswith("no action needed")


def test_fyi_with_an_explicit_reply_uses_it():
    msg = Message(sender="Tower", category="fyi", what="audit found drafts",
                  reply="approve the ones worth running")
    assert render(msg).endswith("approve the ones worth running")


def test_answer_is_re_style_and_needs_no_reply():
    msg = Message(sender="Claude", category="answer", what="re: what is up",
                  affects="The answer.")
    text = render(msg)
    assert text == "Claude — re: what is up\nThe answer."


def test_the_sender_always_leads_every_category():
    for cat in ("action", "alert", "fyi", "answer"):
        text = render(Message(sender="Tobor", category=cat, what="happened"))
        assert text.splitlines()[0].startswith("Tobor — ")


def test_render_is_plain_and_skips_blank_affects_lines():
    msg = Message(sender="t", category="alert", what="broke",
                  affects="line one\n\nline two")
    text = render(msg)
    assert "```" not in text and "|" not in text
    assert text.splitlines() == ["t — broke", "line one", "line two"]


def test_deliver_prefers_the_message_aware_signature():
    seen = {}

    def notify(text, urgent=False, message=None):
        seen.update(text=text, urgent=urgent, message=message)
        return "sent"

    msg = Message(sender="t", category="alert", what="down")
    assert messages.deliver(notify, msg, urgent=True) == "sent"
    assert seen["message"] is msg and seen["urgent"] is True


def test_deliver_falls_back_to_text_for_a_legacy_callable():
    got = []
    msg = Message(sender="t", category="fyi", what="hi")
    messages.deliver(got.append, msg)
    assert got == [render(msg)]


def test_deliver_takes_an_urgent_only_callable():
    got = []

    def notify(text, urgent=False):
        got.append((text, urgent))
        return "sent"

    msg = Message(sender="t", category="alert", what="down")
    assert messages.deliver(notify, msg, urgent=True) == "sent"
    assert got == [(render(msg), True)]


def test_sender_of_uses_the_install_name_or_falls_back():
    assert messages.sender_of(SimpleNamespace(name="Tower")) == "Tower"
    assert messages.sender_of(SimpleNamespace()) == "agentflow"


def test_clean_stem_strips_filename_decoration():
    assert messages.clean_stem("Chat_Readability_Directive") == "Chat readability"
    assert messages.clean_stem("Auto_Fix_The_Thing") == "Fix the thing"
    assert messages.clean_stem("directive-digest") == "Digest"


# --- the decisions title fallback: title -> H1 -> cleaned stem -----------------


def _directive(tmp_path, name="X.md", title=None, body=None):
    path = tmp_path / name
    if body is not None:
        path.write_text(body, encoding="utf-8")
    return SimpleNamespace(repo="R", path=path, queue_label="Blocked",
                           title=title, branch="b")


def test_an_explicit_title_wins():
    d = _directive(Path("x"), title="The real title")
    assert decisions.pending([d])[0]["title"] == "The real title"


def test_the_files_h1_beats_the_stem(tmp_path):
    d = _directive(tmp_path, name="Fix_The_Thing_Directive.md",
                   title="Fix_The_Thing_Directive",       # the scanner's stem fallback
                   body="# Fix the login page\n\nDo it.\n")
    assert decisions.pending([d])[0]["title"] == "Fix the login page"


def test_no_title_and_no_h1_falls_back_to_a_cleaned_stem(tmp_path):
    d = _directive(tmp_path, name="Auto_Repair_The_Directive.md",
                   title="Auto_Repair_The_Directive", body="no heading here\n")
    assert decisions.pending([d])[0]["title"] == "Repair the"


# --- actions: the buttons an ACTION message may carry -------------------------------

def test_action_verbs_are_the_digests_own_verbs():
    assert messages.BUTTON_VERBS == ("retry", "drop", "why", "approve")   # approve N: Queue_Numbered_Actions
    assert Action("retry", "retry 3", 3).verb == "retry"
    with pytest.raises(ValueError):
        Action("merge", "merge 3", 3)          # not a verb a button may promise


def test_buttons_only_ride_on_action_messages():
    acts = (Action("retry", "retry 1", 1),)
    action = Message(sender="t", category="action", what="w", actions=acts)
    fyi = Message(sender="t", category="fyi", what="w", actions=acts)
    assert messages.buttons(action) == acts
    assert messages.buttons(fyi) == ()         # the renderer refuses them elsewhere


def test_a_blocked_decision_offers_all_three_verbs():
    d = Decision(n=3, repo="R", file="X.md", title="x", status="Blocked")
    acts = decisions.actions(d)
    assert [(a.verb, a.target) for a in acts] == [("retry", 3), ("drop", 3), ("why", 3)]
    assert [a.label for a in acts] == ["retry 3", "drop 3", "? 3"]


def test_a_non_actionable_decision_gets_no_buttons():
    for status in ("Review", "Approved"):
        d = Decision(n=5, repo="R", file="X.md", title="x", status=status,
                     waiting_on=("dep",) if status == "Approved" else ())
        assert decisions.actions(d) == ()


def test_the_digest_message_carries_one_row_per_actionable_item(tmp_path):
    from agentflow_loop import tick
    s = SimpleNamespace(name="t", state_dir=tmp_path / "state",
                        log_file=tmp_path / "state" / "agentflow.log",
                        decisions_file=tmp_path / "state" / "decisions.json",
                        decisions_sent=tmp_path / "state" / "decisions.sent")
    blocked = SimpleNamespace(repo="R", path=tmp_path / "B.md", queue_label="Blocked",
                              title="B", branch="b", depends_on=())
    (tmp_path / "B.md").write_text("# Blocked thing\n", encoding="utf-8")
    review = SimpleNamespace(repo="R", path=tmp_path / "V.md", queue_label="Review",
                             title="V", branch="b", depends_on=())
    (tmp_path / "V.md").write_text("# Reviewed thing\n", encoding="utf-8")
    deps = SimpleNamespace(directives=lambda: [blocked, review])
    sent = {}
    out = tick.decisions_pass(s, deps, datetime.now(),
                              lambda text, **kw: sent.update(kw) or "sent")
    msg = sent["message"]
    assert out["sent"] and msg.category == "action"
    assert [(a.verb, a.target) for a in msg.actions] == [("retry", 1), ("drop", 1),
                                                       ("why", 1)]


def test_queued_directives_are_numbered_after_review_and_offer_approve(tmp_path):
    from types import SimpleNamespace
    from agentflow_loop import decisions as dec

    def d(repo, name, status):
        p = tmp_path / repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# {name[:-3]} title\n", encoding="utf-8")
        return SimpleNamespace(repo=repo, path=p, queue_label=status, title="", branch=None)

    rows = dec.pending([d("R", "Q.md", "Queued"), d("R", "V.md", "Review"),
                        d("R", "B.md", "Blocked"), d("R", "I.md", "In progress")])
    assert [r["status"] for r in rows] == ["Blocked", "Review", "Queued"]
    items = dec.number(rows, tmp_path / "decisions.json")
    queued = next(x for x in items if x.status == "Queued")
    assert [a.verb for a in dec.actions(queued)] == ["approve", "why"]
    text = dec.render(items)
    assert "1 queued, waiting on your approval:" in text
    assert f"{queued.n}. Q title (R)" in text and "approve N to start one." in text
