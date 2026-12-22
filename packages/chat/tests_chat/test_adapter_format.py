"""Adapter format(): the loop's Message contract rendered per channel.

Slack gets *bold* markup on the sender; Telegram and the web stay plain. All
three carry the same sender/what/affects/reply structure.
"""

from agentflow_chat.adapters import slack, telegram, web
from agentflow_loop.messages import Message, render


def _alert():
    return Message(sender="Tower", category="alert", what="gateway is down",
                   affects="nothing answers on 127.0.0.1:18789",
                   reply="check the server behind the port")


def _fyi():
    return Message(sender="Laptop", category="fyi", what="Claude is back",
                   affects="unattended work resumes")


def test_telegram_format_is_the_plain_render():
    assert telegram.format(_alert()) == render(_alert())


def test_telegram_format_shows_all_three_lines():
    text = telegram.format(_alert())
    assert text.splitlines() == ["Tower — gateway is down",
                                 "nothing answers on 127.0.0.1:18789",
                                 "check the server behind the port"]


def test_slack_format_bolds_the_sender():
    text = slack.format(_alert())
    assert text.startswith("*Tower* — gateway is down")


def test_slack_format_keeps_the_fyi_tail():
    assert slack.format(_fyi()).endswith("no action needed")


def test_web_format_is_the_same_contract():
    assert web.format(_alert()) == render(_alert())
    assert web.format(_fyi()).endswith("no action needed")
