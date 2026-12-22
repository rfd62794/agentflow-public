"""The decisions register merges with `merge=union` (register SP-02), which keeps both
sides of a conflicting hunk. A row both sides edited then appears twice; this test turns
that into a red run instead of a silent duplicate."""

import collections
import re
from pathlib import Path

REGISTER = (Path(__file__).resolve().parents[3] / "docs" / "decisions"
            / "standing-grants-and-decisions-register.md")


def test_every_register_row_id_appears_once():
    text = REGISTER.read_text(encoding="utf-8")
    ids = collections.Counter(re.findall(r"^\| ([A-Z]+-\d+) \|", text, re.M))
    assert ids, "no register rows found"
    dupes = sorted(k for k, n in ids.items() if n > 1)
    assert not dupes, f"register row IDs listed more than once (fix the union merge): {dupes}"
