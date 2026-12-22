"""Docs point at files that exist (register PC-02): a plain check, so no
reviewer spends a model run following links.

Two rules. Every relative markdown link in any tracked-style .md resolves. And
in the canonical docs (the root .md files and docs/*.md) every backticked path
under a top-level folder of this repo exists, unless FOREIGN names it - those
are paths in other repos or names that only look like paths.
"""

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"}
LINK = re.compile(r'(?<!!)\[[^\]\n]*\]\(([^)\s]+)(?:\s+"[^"]*")?\)')
TICK = re.compile(r"`((?:packages|docs|scripts|tools|infra|install)/[A-Za-z0-9_./-]+)`")
FENCE = re.compile(r"^\s*(```|~~~)")

FOREIGN = {
    "docs/identity/mailbox.aliases": "made by the first alias rule (docs/MAILBOX.md)",
    "docs/tower-notes.md": "lives on another repo's tower/notes branch",
    "docs/AFFECTED_TESTS.md": "RFDGameStudio's file, cited as prior art",
    "docs/children.json": "a managed repo's file, read by the repo manager",
    "docs/status.md": "a managed repo's file, read by the repo manager",
    "tools/list": "an MCP method name",
}


def _md_files():
    """Tracked .md files in a checkout (old worktrees and scratch folders are
    gitignored, not docs); every .md in an export, which has no git."""
    if (ROOT / ".git").exists():
        out = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z", "--", "*.md"],
            capture_output=True, text=True, encoding="utf-8", timeout=60,
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if out.returncode == 0:
            return [ROOT / rel for rel in out.stdout.split("\0")
                    if rel and (ROOT / rel).is_file()]
    return [path for path in ROOT.rglob("*.md")
            if not SKIP_DIRS.intersection(path.relative_to(ROOT).parts)]


def _lines(path: Path):
    """(line number, text) for each line outside fenced code blocks."""
    inside = False
    for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if FENCE.match(line):
            inside = not inside
            continue
        if not inside:
            yield n, line


def broken_links(paths, root: Path = ROOT) -> list[str]:
    bad = []
    for path in paths:
        for n, line in _lines(path):
            for m in LINK.finditer(re.sub(r"`[^`]*`", "", line)):
                target = m.group(1).split("#", 1)[0]
                if not target or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target):
                    continue
                resolved = root / target.lstrip("/") if target.startswith("/") \
                    else path.parent / target
                if not resolved.exists():
                    bad.append(f"{path.relative_to(root).as_posix()}:{n}: {m.group(1)}")
    return bad


def broken_paths(paths, root: Path = ROOT) -> list[str]:
    bad = []
    for path in paths:
        for n, line in _lines(path):
            for m in TICK.finditer(line):
                target = m.group(1).rstrip(".")
                if target in FOREIGN or (root / target).exists():
                    continue
                bad.append(f"{path.relative_to(root).as_posix()}:{n}: {target}")
    return bad


def test_relative_markdown_links_resolve():
    assert broken_links(_md_files()) == []


def test_canonical_docs_name_paths_that_exist():
    canonical = sorted(ROOT.glob("*.md")) + sorted((ROOT / "docs").glob("*.md"))
    assert canonical, "no docs found - is ROOT right?"
    assert broken_paths(canonical) == []


def test_the_checks_catch_a_broken_link_and_path(tmp_path):
    fake = tmp_path / "x.md"
    fake.write_text("[a](nope.md) [ok](x.md) [web](https://example.invalid/a)\n"
                    "`packages/nope/gone.py`\n```\n[b](skip.md) `packages/skip.py`\n```\n",
                    encoding="utf-8")
    assert broken_links([fake], tmp_path) == ["x.md:1: nope.md"]
    assert broken_paths([fake], tmp_path) == ["x.md:2: packages/nope/gone.py"]


def test_every_foreign_entry_is_still_cited():
    """An exemption nobody cites any more is a hole for a real break."""
    text = "\n".join(p.read_text(encoding="utf-8", errors="replace")
                     for p in sorted(ROOT.glob("*.md")) + sorted((ROOT / "docs").glob("*.md")))
    assert [p for p in FOREIGN if f"`{p}`" not in text] == []


def test_in_a_checkout_only_tracked_docs_are_read(tmp_path, monkeypatch):
    """An old worktree's or scratch folder's docs are gitignored, not docs."""
    import tests_loop.test_docs_links as mod
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.md").write_text("[ok](a.md)\n", encoding="utf-8")
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch" / "b.md").write_text("[gone](nope.md)\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.md"], check=True)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    assert [p.name for p in mod._md_files()] == ["a.md"]
