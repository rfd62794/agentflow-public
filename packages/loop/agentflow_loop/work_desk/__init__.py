"""`agentflow work-desk`: one page for the whole workspace, no model calls.

Split by job so each file stays small and testable with fakes:

    model.py        the dataclasses and the JSON shape (the contract the renderers read)
    seams.py        the thin real seams: git, gh, filesystem, queue scan, clock
    index.py        REPOS.md / board / config -> purpose line and theme per repo
    repo_facts.py   git + PR facts for one repo, and the derived risk flags
    queue_facts.py  queue counts, Blocked rows and the oldest Review rows per repo
    decisions.py    docs/work_desk/decisions.toml (a bad file is a finding, never a crash)
    harness.py      the harness section: Review pile, live runs, budget, autopilot
    collect.py      the orchestrator that joins them into one model
    render_html.py  the self-contained HTML fragment (no external requests)
    render_text.py  the compact terminal summary

Read-only by construction: no fetch, no queue write, nothing outside the page the
caller asks for with --html.
"""
