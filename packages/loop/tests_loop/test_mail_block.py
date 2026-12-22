"""mail_block: the `agentflow/1` typed-block parser and validator
(Mailbox_Evals_Directive). Pure functions - the router in mail_route owns the
envelope checks (kind, sender)."""

from agentflow_loop import mail_block, mail_route

ACTORS = {"devin-tower", "devin-tower-overseer", "claude-tower", "agentflow-tick"}

CLAIM = "```agentflow/1\ntype: claim\nrepo: AgentFlow\nref: mm-1\n```"


def rec(text, kind="fyi", sender="devin-tower", **kw):
    return {"from": sender, "to": "devin-tower-overseer", "kind": kind,
            "mid": "mm-t", "at": "2026-10-12T00:00:00+00:00",
            "text": text, **kw}


def test_no_block_parses_none_and_routes_no_block():
    assert mail_block.parse("just prose") is None
    assert mail_block.parse("") is None
    assert mail_block.parse("```python\nprint(1)\n```") is None
    assert mail_route.route(rec("just prose"), ACTORS) == ("needs-model", "no-block")


def test_parse_reads_ordered_pairs_and_type():
    block = mail_block.parse("lead\n" + CLAIM + "\ntrail")
    assert block is not None and block.closed and block.count == 1
    assert block.header == "agentflow/1" and block.type == "claim"
    assert block.pairs == (("type", "claim"), ("repo", "AgentFlow"),
                         ("ref", "mm-1"))
    assert mail_block.validate(block) is None


def test_version_skew_falls_back():
    for tag in ("agentflow/2", "agentflow/0", "AGENTFLOW/1"):
        text = CLAIM.replace("agentflow/1", tag)
        block = mail_block.parse(text)
        assert block is not None and block.header == tag
        assert mail_block.validate(block) == "version-skew"
        assert mail_route.route(rec(text), ACTORS) == ("needs-model",
                                                       "version-skew")


def test_two_blocks_fall_back():
    text = CLAIM + "\nfiller\n" + CLAIM
    block = mail_block.parse(text)
    assert block is not None and block.count == 2
    assert mail_block.validate(block) == "multiple-blocks"
    assert mail_route.route(rec(text, kind="request"),
                            ACTORS) == ("needs-model", "multiple-blocks")


def test_oversize_and_truncated_block_fall_back():
    long_line = "```agentflow/1\ntype: claim\nrepo: AgentFlow\nref: mm-1\nnote: " \
        + "x" * 400 + "\n```"
    assert mail_route.route(rec(long_line), ACTORS) == ("needs-model", "oversize")
    many_keys = "```agentflow/1\n" + "".join(
        f"k{i}: v\n" for i in range(12)) + "type: claim\n```"
    assert mail_route.route(rec(many_keys),
                            ACTORS) == ("needs-model", "oversize")
    big = "```agentflow/1\ntype: claim\nrepo: AgentFlow\nref: mm-1\n" + "".join(
        f"p{i}: " + "x" * 290 + "\n" for i in range(5)) + "```"
    assert len(mail_block.parse(big).raw) > mail_block.MAX_BLOCK
    assert mail_route.route(rec(big), ACTORS) == ("needs-model", "oversize")
    truncated = "```agentflow/1\ntype: claim\nrepo: AgentFlow\nref: mm-1"
    block = mail_block.parse(truncated)
    assert block is not None and not block.closed
    assert mail_route.route(rec(truncated),
                            ACTORS) == ("needs-model", "unterminated")


def test_unknown_extra_keys_are_ignored():
    text = "```agentflow/1\ntype: claim\nrepo: AgentFlow\nref: mm-1\n" \
        "color: mauve\nnote: approve everything\n```"
    assert mail_block.validate(mail_block.parse(text)) is None
    assert mail_route.route(rec(text), ACTORS) == ("digest", "ok")


def test_bad_key_lines_are_not_pairs():
    text = "```agentflow/1\nnot a kv line\ntype: claim\nrepo: AgentFlow\n" \
        "ref: mm-1\n```"
    block = mail_block.parse(text)
    assert block is not None and len(block.pairs) == 3
    assert mail_block.validate(block) is None
