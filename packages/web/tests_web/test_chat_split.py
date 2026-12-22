"""The /chat split: the claude and devin terminal panes sit side by side on top, and the
Quick commands conversation is framed from /chat/quick below them - a sent command then
reloads only that frame, so the terminals' ttyd sessions (one CLI per websocket) survive.
A chat lane is never framed as a terminal pane - it would nest the page in itself - and a
missing terminal pane is a quiet "not configured" box."""

from agentflow_web import pages

CLAUDE = {"name": "Claude", "agent": "claude", "kind": "terminal",
          "url": "http://127.0.0.1:7681", "up": True}
DEVIN = {"name": "Devin", "agent": "devin", "kind": "terminal",
         "url": "http://127.0.0.1:7682", "up": False}
TOBOR = {"name": "Tobor", "agent": "tobor", "kind": "chat", "url": "/chat", "up": None}

D = {"messages": [{"ts": "13:00", "who": "you", "text": "hi"}], "busy": False}


def test_chat_frames_the_two_terminal_panes_claude_first():
    html = pages.chat(D, "t0k", [CLAUDE, DEVIN, TOBOR])
    assert html.count("<iframe") == 3                    # claude, devin, quick
    assert html.index('src="http://127.0.0.1:7681"') < html.index('src="http://127.0.0.1:7682"')
    assert ">up</span>" in html and ">down</span>" in html and "open in tab" in html


def test_chat_frames_quick_commands_and_has_no_inline_form():
    html = pages.chat(D, "t0k", [CLAUDE, DEVIN])
    assert '<iframe class="pane quick" src="/chat/quick" title="Quick commands"></iframe>' in html
    assert "<form" not in html                          # the form lives inside the frame
    assert 'class="msg' not in html                     # and so does the conversation


def test_chat_never_frames_the_chat_lane():
    for panes in ([CLAUDE, DEVIN, TOBOR], [dict(CLAUDE, url="/chat"), TOBOR]):
        html = pages.chat(D, "t0k", panes)
        assert 'src="/chat"' not in html and 'src="/chat?' not in html


def test_a_missing_terminal_pane_is_a_not_configured_box():
    html = pages.chat(D, "t0k", [DEVIN])
    assert html.count("<iframe") == 2                   # devin, quick
    assert 'src="http://127.0.0.1:7682"' in html
    assert "Not configured" in html and 'agent = "claude"' in html


def test_chat_with_no_panes_still_renders_the_quick_frame():
    html = pages.chat(D, "t0k")
    assert html.count("<iframe") == 1                   # just the quick frame
    assert 'src="/chat/quick"' in html
    assert "Quick commands" in html
