from datetime import datetime
from types import SimpleNamespace

from agentflow_board import render

WHEN = datetime(2026, 9, 21, 12, 0)


def row(name, tier, flags=(), waiting=(), nxt="", days=3):
    health = SimpleNamespace(exists=True, days=days)
    return SimpleNamespace(name=name, tier=tier, flags=list(flags), waiting=list(waiting), next=nxt, what="", health=health)


def page(**extras):
    rows = [row("Alpha", "active", flags=[("warn", "2 uncommitted files")], waiting=["DNS record"], nxt="Ship it"),
            row("Delta", "untriaged")]
    cfg = {"housekeeping": ["Remove RFDArcadeServe"], "wip_limit": 4}
    queue = {"Review": [{"repo": "Alpha", "file": "X.md", "title": "X", "assigned": "devin", "branch": "b"}]}
    x = render.Extras(**extras)
    return (render.render_md(cfg, rows, [("warn", "new folder: C:/GitHub/Junk")], WHEN, queue, x),
            render.render_html(cfg, rows, [], WHEN, queue, x))


def test_plain_page_keeps_the_pulse_sections():
    md, html = page()
    for heading in ("# Portfolio status", "## Needs attention", "## Waiting on you", "## Queue", "## Active (1)",
                    "## Untriaged (found by the agents) (1)"):
        assert heading in md
    assert "- [ ] Alpha: DNS record" in md and "- [ ] Housekeeping: Remove RFDArcadeServe" in md
    assert "<title>Portfolio status</title>" in html


def test_focus_block_leads_the_page():
    md, html = page(focus="Alpha", focus_next="Ship it", focus_waiting=["DNS record"],
                    focus_queue=[{"status": "Review", "repo": "Alpha", "file": "X.md"}])
    assert md.index("## Focus: Alpha") < md.index("## Needs attention")
    assert "**Next:** Ship it" in md and "- Review: Alpha / X.md" in md
    assert "Focus: Alpha" in html


def test_proposals_are_numbered_with_how_to_answer():
    md, html = page(proposals=[("P3", "park Alpha? no commit for 45 days")])
    assert "- [ ] P3: park Alpha? no commit for 45 days (reply `yes P3` or `no P3`)" in md
    assert "reply yes P3 / no P3" in html


def test_remote_summary_renders_read_only_and_a_missing_one_says_so():
    summary = {"install": "tower-b", "generated_at": "2026-09-21T07:30", "focus": "Service",
               "projects": [{"name": "Service", "tier": "active", "next": "fix export", "waiting_count": 2,
                             "flags": [["warn", "1 commit not pushed"]]}]}
    md, html = page(remotes=[{"label": "Work", "summary": summary}, {"label": "Lab", "summary": None, "error": "404"}])
    assert "## Work (read-only, tower-b, generated 2026-09-21T07:30) · focus: Service" in md
    assert "| Service | active | 2 | fix export | 1 commit not pushed |" in md
    assert "## Lab (read-only)" in md and "Not available: 404" in md
    assert "read-only · tower-b" in html and "Not available: 404" in html


def test_html_escapes_everything_it_is_given():
    md, html = page(focus="<script>", focus_next="a & b")
    assert "&lt;script&gt;" in html and "Focus: <script>" not in html
    assert "a &amp; b" in html


def test_children_render_under_their_parent_project():
    """A repo's declared children (docs/children.json) show as `↳` rows under
    the parent, each with its next step and open questions."""
    parent = row("Studio", "active", nxt="build more demos")
    parent.children = [{"id": "shoal", "label": "Shoal demo",
                        "next": "wire the fish", "questions": 2},
                       {"id": "coral", "label": "", "next": "", "questions": 0}]
    cfg = {"housekeeping": [], "wip_limit": 4}
    md = render.render_md(cfg, [parent], [], WHEN, {}, render.Extras())
    html = render.render_html(cfg, [parent], [], WHEN, {}, render.Extras())
    assert "| ↳ shoal: Shoal demo | | | wire the fish (2 open questions) |" in md
    assert "| ↳ coral: coral | | | - |" in md
    assert "↳ shoal" in html and "wire the fish" in html and "open questions" in html
