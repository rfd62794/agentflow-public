"""The /chat/quick frame: only the Quick commands conversation - message list, busy note,
form - in a minimal page with the site CSS but no top nav and no terminal panes. The last
message carries id="last" and the input autofocuses, so a fresh load lands at the bottom
of the list with no JavaScript; while Claude is answering, a <meta> refresh reloads the
frame every few seconds."""

from agentflow_web import pages

D = {"messages": [{"ts": "13:00", "who": "you", "text": "one"},
                  {"ts": "13:01", "who": "claude", "text": "two"}],
     "busy": False}


def test_the_frame_has_the_form_the_token_and_the_frame_field():
    html = pages.chat_quick(D, "t0k")
    assert 'action="/chat"' in html
    assert 'name="token" value="t0k"' in html
    assert 'name="frame" value="quick"' in html


def test_the_frame_has_no_iframe_and_no_nav():
    html = pages.chat_quick(D, "t0k")
    assert "<iframe" not in html
    assert '<nav class="topnav">' not in html           # no top nav in a frame


def test_the_last_message_carries_the_anchor_and_the_input_autofocuses():
    html = pages.chat_quick(D, "t0k")
    assert html.count('id="last"') == 1
    assert "two" in html[html.index('id="last"'):]      # the newest message is last
    assert "autofocus" in html
    # Scrolling needs no script; the only script is the shared-room repaint, which
    # reloads this frame alone (never /chat and its terminals) and only with no draft.
    assert html.count("<script") == 1 and "location.reload()" in html and "top." not in html


def test_busy_shows_the_note_and_a_meta_refresh_not_javascript():
    html = pages.chat_quick(dict(D, busy=True), "t0k")
    assert "Claude is answering" in html
    assert 'http-equiv="refresh" content="4"' in html
    assert "<script" not in html


def test_an_empty_conversation_still_renders_the_form():
    html = pages.chat_quick({"messages": [], "busy": False}, "t0k")
    assert 'id="last"' not in html
    assert 'action="/chat"' in html
