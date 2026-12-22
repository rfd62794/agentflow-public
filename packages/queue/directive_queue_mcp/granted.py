"""Renders the devin allow-list into the sentence every dispatch prompt carries:
what this run may do, from the SAME source write_devin_config reads. A run that
has to discover its boundary by getting refused has already lost the dispatch;
telling it up front is cheaper than a dead run and a diagnosed Blocked row.
"""

from __future__ import annotations


def granted_surface(allow: list[str], extra_allow: list[str] | None = None) -> str:
    """One paragraph: the Exec prefixes, mcp tools and Read paths this run may
    use, plus this run's own declared `## Sandbox needs` grants if any, ending
    with the stop-here sentence. Never raises. `allow`/`extra_allow` order is
    preserved; duplicates (an extra_allow entry already in allow) are not repeated.
    """
    exec_rules = [r[len("Exec("):-1] for r in allow if r.startswith("Exec(")]
    mcp_rules = [r for r in allow if r.startswith("mcp__")]
    read_rules = [r[len("Read("):-1] for r in allow if r.startswith("Read(")]
    extra = [r for r in (extra_allow or []) if r not in allow]
    parts = []
    if exec_rules:
        parts.append("run: " + ", ".join(exec_rules))
    if mcp_rules:
        parts.append("call: " + ", ".join(mcp_rules))
    if read_rules:
        parts.append("read: " + ", ".join(read_rules))
    if extra:
        parts.append("this directive's own declared grants: " + ", ".join(extra))
    body = "; ".join(parts) if parts else "nothing beyond reading and writing your worktree"
    return (
        "You may " + body + ". Anything else needs confirmation and ENDS the "
        "run -- do not try another route, another shell, or another form of the "
        "same command. Write the exact command you needed in the Status row via "
        "set_directive_status and stop."
    )
