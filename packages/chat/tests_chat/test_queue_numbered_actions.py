"""Queue actions by number: `approve 3` / `done 2` / `requeue 5` through the decisions numbering."""

from pathlib import Path
from types import SimpleNamespace

from agentflow_chat import router
from agentflow_chat.services import AgentFlowServices


def test_a_number_classifies_as_a_queue_action_and_words_do_not():
    assert router.classify("approve 3") == ("queue_action", "approve 3")
    assert router.classify("Done 12") == ("queue_action", "done 12")
    assert router.classify("requeue 5") == ("queue_action", "requeue 5")
    assert router.classify("approve Only.md") == ("queue_action", "approve Only.md")   # unchanged
    assert router.classify("approve three")[0] == "ask"
    assert router.classify("retry 2") == ("reply", "retry 2")                        # unchanged


class Service:
    def __init__(self):
        self.calls = []

    def approve(self, repo, filename, actor=None):
        self.calls.append(("approve", repo, filename, actor))
        return {"repo": repo, "file": filename, "status": "Approved"}

    def mark_done(self, repo, filename, actor=None):
        self.calls.append(("done", repo, filename, actor))
        return {"error": "refused: not merged"}


def svc(tmp_path, numbered):
    s = AgentFlowServices(SimpleNamespace(workspace=tmp_path, protected=frozenset()),
                          actor="robert-claude-laptop")
    s._queue_service = Service()
    s._numbered = lambda n: numbered.get(n)
    return s


def test_a_number_resolves_through_the_decisions_numbering(tmp_path):
    s = svc(tmp_path, {3: ("DemoRepo", "Phase_1_Directive.md")})
    assert s.queue_action("approve 3", None) == "DemoRepo / Phase_1_Directive.md: Approved"
    assert s._queue_service.calls == [("approve", "DemoRepo", "Phase_1_Directive.md",
                                       "robert-claude-laptop")]


def test_an_unknown_number_is_no_such_item_and_a_refusal_is_verbatim(tmp_path):
    s = svc(tmp_path, {2: ("R", "B.md")})
    assert s.queue_action("approve 9", None).startswith("no such item: 9")
    assert s._queue_service.calls == []
    assert s.queue_action("done 2", None) == "refused: not merged"


def test_an_approve_button_tap_is_the_typed_command():
    from agentflow_chat.adapters import telegram
    assert telegram._desugar("approve:3") == "approve 3"
    assert router.classify(telegram._desugar("approve:3")) == ("queue_action", "approve 3")
