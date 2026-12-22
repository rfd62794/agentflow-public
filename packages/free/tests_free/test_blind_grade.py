"""blind_grade: the blind A/B harness is blind, reproducible and scorable.

Synthetic pairs only - invented text in tmp dirs, no real served notes, no
network. The sheet must carry nothing that names a source; the score math is
exact (the 16/20 fixture is 0.80 and PASSes, 15/20 FAILs).
"""

import json
import re
from pathlib import Path

from agentflow_free import blind_grade


def _note(stage, key, iso, model, body):
    return (f"# {stage}: {key} ({iso}) - advisory, free lane, "
            f"model {model}\n\n{body}\n")


def _served(tmp_path, notes):
    folder = tmp_path / "served"
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in notes:
        (folder / name).write_text(text, encoding="utf-8")
    return folder


def _pairs(tmp_path, n=20, incomplete=()):
    folder = tmp_path / "pairs"
    folder.mkdir(parents=True, exist_ok=True)
    texts = {}
    for i in range(1, n + 1):
        ident = f"case{i:03d}"
        cand = f"free draft paragraph {i}: invented prose for task {i}."
        ref = f"polished paragraph {i}: invented prose for task {i}."
        texts[ident] = (cand, ref)
        (folder / f"{ident}.candidate.txt").write_text(
            cand + "\n", encoding="utf-8")
        if ident not in incomplete:
            (folder / f"{ident}.reference.txt").write_text(
                ref + "\n", encoding="utf-8")
    return folder, texts


def _sheet_items(sheet_text):
    """{item: {"A": text, "B": text}} parsed back out of sheet.md."""
    items = {}
    parts = re.split(r"^## Item (\d+)\s*$", sheet_text, flags=re.M)
    for i in range(1, len(parts), 2):
        sides = re.split(r"^### ([AB])\s*$", parts[i + 1], flags=re.M)
        items[parts[i]] = {"A": sides[2].strip(), "B": sides[4].strip()}
    return items


def _verdicts(path, rows):
    Path(path).write_text(
        "".join(json.dumps(r) + "\n" if isinstance(r, dict) else r + "\n"
                for r in rows), encoding="utf-8")
    return path


def _sheet_key(tmp_path, n=20, seed=3):
    pairs, texts = _pairs(tmp_path, n=n)
    out = tmp_path / "sheet"
    blind_grade.build_sheet(pairs, out, seed=seed)
    return json.loads((out / "key.json").read_text(encoding="utf-8")), \
        out / "key.json"


# ---- build_sheet --------------------------------------------------------------

def test_sheet_is_blind_and_the_key_matches_it(tmp_path):
    pairs, texts = _pairs(tmp_path, n=20)
    out = tmp_path / "sheet"
    result = blind_grade.build_sheet(pairs, out, seed=1)
    assert result["items"] == 20 and result["incomplete"] == []
    sheet = (out / "sheet.md").read_text(encoding="utf-8")
    key = json.loads((out / "key.json").read_text(encoding="utf-8"))
    items = _sheet_items(sheet)
    assert len(items) == 20
    assert sheet.startswith(blind_grade.INSTRUCTIONS)
    low = sheet.lower()
    assert "candidate" not in low and "reference" not in low
    assert "model" not in low
    for ident in texts:
        assert ident not in sheet
    for path in pairs.iterdir():
        assert path.name not in sheet
    # the text under each side is the text the key says sits there
    for item, sides in items.items():
        entry = key["items"][item]
        cand_text, ref_text = texts[entry["id"]]
        assert {entry["candidate"], entry["reference"]} == {"A", "B"}
        assert sides[entry["candidate"]] == cand_text
        assert sides[entry["reference"]] == ref_text


def test_sheet_is_deterministic_and_seed_changes_assignment(tmp_path):
    pairs, _ = _pairs(tmp_path, n=20)
    out1, out2, out3 = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    blind_grade.build_sheet(pairs, out1, seed=7)
    blind_grade.build_sheet(pairs, out2, seed=7)
    assert (out1 / "sheet.md").read_bytes() == (out2 / "sheet.md").read_bytes()
    assert (out1 / "key.json").read_bytes() == (out2 / "key.json").read_bytes()
    blind_grade.build_sheet(pairs, out3, seed=8)
    k1 = json.loads((out1 / "key.json").read_text())["items"]
    k3 = json.loads((out3 / "key.json").read_text())["items"]
    assert ([k1[i]["candidate"] for i in sorted(k1)]
            != [k3[i]["candidate"] for i in sorted(k3)])


def test_ab_assignment_is_balanced_over_200_pairs(tmp_path):
    pairs, _ = _pairs(tmp_path, n=200)
    out = tmp_path / "sheet"
    blind_grade.build_sheet(pairs, out, seed=1)
    key = json.loads((out / "key.json").read_text())["items"]
    share = sum(1 for e in key.values() if e["candidate"] == "A") / len(key)
    assert 0.40 <= share <= 0.60


def test_incomplete_pair_is_reported_and_excluded(tmp_path):
    pairs, _ = _pairs(tmp_path, n=5, incomplete={"case002"})
    out = tmp_path / "sheet"
    result = blind_grade.build_sheet(pairs, out, seed=1)
    assert result["incomplete"] == ["case002"] and result["items"] == 4
    sheet = (out / "sheet.md").read_text(encoding="utf-8")
    assert sheet.count("## Item") == 4
    key = json.loads((out / "key.json").read_text())
    assert all(e["id"] != "case002" for e in key["items"].values())
    # the verdicts template lines up with the items
    tmpl = (out / "verdicts.template.jsonl").read_text().splitlines()
    assert [json.loads(t) for t in tmpl] == [
        {"item": f"{i:02d}", "verdict": ""} for i in range(1, 5)]


# ---- score --------------------------------------------------------------------

def test_score_16_of_20_is_exactly_080_and_passes(tmp_path):
    key, key_path = _sheet_key(tmp_path, n=20)
    items = sorted(key["items"])
    verdicts = []
    for i, item in enumerate(items):
        entry = key["items"][item]
        if i < 13:
            v = "both"                       # candidate and reference fine
        elif i < 16:
            v = entry["candidate"].lower()   # only the candidate's side
        elif i < 19:
            v = entry["reference"].lower()   # only the reference
        else:
            v = "neither"
        verdicts.append({"item": item, "verdict": v})
    vpath = _verdicts(tmp_path / "verdicts.jsonl", verdicts)
    res = blind_grade.score(key_path, vpath)
    assert res["graded"] == 20 and res["candidate_acceptable"] == 16
    assert res["acceptable_rate"] == 0.80
    assert res["acceptable_percent"] == 80.0
    assert res["verdict"] == "PASS"
    assert res["head_to_head"] == {"only_candidate": 3, "only_reference": 3,
                                   "both": 13, "neither": 1}
    assert res["reference_acceptable"] == 16
    report = blind_grade.render_score(res)
    assert "\nPASS\n" in report or report.strip().endswith("PASS")


def test_score_15_of_20_fails(tmp_path):
    key, key_path = _sheet_key(tmp_path, n=20)
    items = sorted(key["items"])
    verdicts = [{"item": item,
                 "verdict": ("both" if i < 15 else "neither")}
                for i, item in enumerate(items)]
    vpath = _verdicts(tmp_path / "verdicts.jsonl", verdicts)
    res = blind_grade.score(key_path, vpath)
    assert res["candidate_acceptable"] == 15
    assert res["acceptable_rate"] == 0.75
    assert res["verdict"] == "FAIL"


def test_score_verdicts_map_case_insensitively(tmp_path):
    key, key_path = _sheet_key(tmp_path, n=4)
    items = sorted(key["items"])
    e = key["items"]
    verdicts = [
        {"item": items[0], "verdict": "BOTH"},
        {"item": items[1], "verdict": "Neither"},
        {"item": items[2], "verdict": e[items[2]]["candidate"]},
        {"item": items[3], "verdict": e[items[3]]["reference"].lower()},
    ]
    vpath = _verdicts(tmp_path / "v.jsonl", verdicts)
    res = blind_grade.score(key_path, vpath)
    assert res["graded"] == 4
    assert res["candidate_acceptable"] == 2     # both + its own side
    assert res["reference_acceptable"] == 2     # both + its own side
    assert res["head_to_head"] == {"only_candidate": 1, "only_reference": 1,
                                   "both": 1, "neither": 1}
    assert res["verdict"] == "FAIL"             # fewer than 10 graded


def test_score_ungraded_and_unknown_items(tmp_path):
    key, key_path = _sheet_key(tmp_path, n=12)
    items = sorted(key["items"])
    verdicts = [{"item": item, "verdict": "both"} for item in items[:10]]
    verdicts += [
        {"item": items[10], "verdict": ""},          # blank -> ungraded
        {"item": items[11], "verdict": "maybe"},     # invalid -> ungraded
        {"item": "77", "verdict": "a"},              # unknown item -> error
        "this is not json",                          # malformed -> error
    ]
    vpath = _verdicts(tmp_path / "v.jsonl", verdicts)
    res = blind_grade.score(key_path, vpath)
    assert res["graded"] == 10
    assert res["ungraded"] == items[10:]
    assert len(res["errors"]) == 2
    assert any(e.get("item") == "77" for e in res["errors"])
    # ungraded items never enter the denominator or count as acceptable
    assert res["acceptable_rate"] == 1.0
    assert res["verdict"] == "PASS"


def test_score_under_ten_graded_never_passes(tmp_path):
    key, key_path = _sheet_key(tmp_path, n=12)
    items = sorted(key["items"])
    verdicts = [{"item": item, "verdict": "both"} for item in items[:9]]
    verdicts += [{"item": item, "verdict": ""} for item in items[9:]]
    vpath = _verdicts(tmp_path / "v.jsonl", verdicts)
    res = blind_grade.score(key_path, vpath)
    assert res["graded"] == 9 and res["acceptable_rate"] == 1.0
    assert res["verdict"] == "FAIL"
    report = blind_grade.render_score(res)
    assert "only 9 items graded" in report
    assert blind_grade.write_score(res, tmp_path / "r.md").exists()


def test_score_flags_a_miscalibrated_grader(tmp_path):
    key, key_path = _sheet_key(tmp_path, n=10)
    items = sorted(key["items"])
    # candidate accepted everywhere, reference only twice -> sanity flag
    verdicts = [{"item": item,
                 "verdict": ("both" if i < 2
                             else key["items"][item]["candidate"].lower())}
                for i, item in enumerate(items)]
    vpath = _verdicts(tmp_path / "v.jsonl", verdicts)
    res = blind_grade.score(key_path, vpath)
    assert res["reference_acceptable_rate"] == 0.2
    assert any("miscalibrated" in note for note in res["notes"])


# ---- collect_candidates -------------------------------------------------------

def test_collect_strips_the_header_and_never_writes_to_served(tmp_path):
    served = _served(tmp_path, [
        ("2026-10-07-drafts-pr-12.md",
         _note("drafts", "pr:12", "2026-10-07T09:00:00", "groq/fakemodel",
               "A usable PR body.")),
        ("2026-10-07-reviews-r1.md",
         _note("reviews", "r:1", "2026-10-07T09:05:00", "groq/fakemodel",
               "VERDICT: PASS")),
    ])
    before = sorted(p.name for p in served.iterdir())
    out = tmp_path / "pairs"
    res = blind_grade.collect_candidates(served, out, n=20)
    assert res["collected"] == ["2026-10-07-drafts-pr-12"]
    assert res["skipped_stage"] == 1
    cand = (out / "2026-10-07-drafts-pr-12.candidate.txt").read_text(
        encoding="utf-8")
    assert "groq/fakemodel" not in cand and "advisory" not in cand
    assert cand.strip() == "A usable PR body."
    assert sorted(p.name for p in served.iterdir()) == before
    meta = json.loads((out / "candidates.json").read_text(encoding="utf-8"))
    assert meta["candidates"][0]["model"] == "groq/fakemodel"


def test_collect_skips_secret_shaped_notes_without_copying(tmp_path):
    served = _served(tmp_path, [
        ("2026-10-06-drafts-a.md",
         _note("drafts", "a", "2026-10-06T09:00:00", "m", "clean body")),
        ("2026-10-07-drafts-b.md",
         _note("drafts", "b", "2026-10-07T09:00:00", "m",
               "run with OPENROUTER_API_KEY=sk-or-abc123def456 set")),
    ])
    out = tmp_path / "pairs"
    res = blind_grade.collect_candidates(served, out, n=20)
    assert res["skipped_secret"] == 1
    assert res["collected"] == ["2026-10-06-drafts-a"]
    assert not (out / "2026-10-07-drafts-b.candidate.txt").exists()
    # the invented key-shaped string never lands in any output file
    for path in out.iterdir():
        assert "sk-or-abc123def456" not in path.read_text(encoding="utf-8")


def test_collect_skips_out_of_scope_keys(tmp_path):
    served = _served(tmp_path, [
        ("2026-10-07-drafts-service-thing.md",
         _note("drafts", "ProtectedLists: daily summary",
               "2026-10-07T09:00:00", "m", "body")),
        ("2026-10-06-drafts-plain.md",
         _note("drafts", "pr:9", "2026-10-06T09:00:00", "m", "body")),
    ])
    out = tmp_path / "pairs"
    res = blind_grade.collect_candidates(served, out, n=20)
    assert res["skipped_scope"] == 1
    assert res["collected"] == ["2026-10-06-drafts-plain"]


def test_collect_copies_at_most_n_newest_first(tmp_path):
    notes = [(f"2026-10-0{i}-drafts-k{i}.md",
              _note("drafts", f"k{i}", f"2026-10-0{i}T08:00:00", "m",
                    f"body {i}"))
             for i in range(1, 6)]
    served = _served(tmp_path, notes)
    out = tmp_path / "pairs"
    res = blind_grade.collect_candidates(served, out, n=3)
    assert len(res["collected"]) == 3
    assert res["collected"] == ["2026-10-05-drafts-k5",
                                "2026-10-04-drafts-k4",
                                "2026-10-03-drafts-k3"]


# ---- package boundary -----------------------------------------------------------

def test_no_agentflow_loop_or_network_imports(tmp_path):
    src = Path(blind_grade.__file__).read_text(encoding="utf-8")
    imported = {m.group(1) for m in re.finditer(
        r"^\s*(?:from|import)\s+([A-Za-z0-9_]+)", src, re.M)}
    forbidden = {"agentflow_loop", "urllib", "requests", "httpx", "aiohttp",
                 "http", "socket", "ssl"}
    assert not (imported & forbidden)
    assert imported <= {"__future__", "argparse", "json", "random", "re",
                        "sys", "datetime", "pathlib"}


# --- secret-pattern coverage (fake values built from repeated characters) ---

def _flagged(line):
    return blind_grade._looks_secret(line)


def test_secret_flags_anthropic_style_key():
    assert _flagged("key is " + "sk-ant-api03-" + "A" * 20)


def test_secret_flags_openai_project_style_key():
    assert _flagged("key is " + "sk-proj-" + "B" * 20 + "_" + "c" * 4)


def test_secret_flags_hugging_face_token():
    assert _flagged("token " + "hf_" + "D" * 12)


def test_secret_flags_short_github_token():
    assert _flagged("pushed with " + "ghp_" + "E" * 8)
    assert _flagged("pushed with " + "github_pat_" + "F" * 8)


def test_secret_flags_name_ending_in_digit():
    assert _flagged("API_KEY2=" + "x" * 6)
    assert _flagged("DB_PASSWORD1 = " + "y" * 6)


def test_secret_keeps_newer_provider_shapes():
    assert _flagged("gsk_" + "G" * 12)
    assert _flagged("glpat-" + "H" * 12)


def test_secret_ignores_ordinary_prose():
    for line in (
        "the sk metric and the task-force sk plan",
        "task-management and disk-partition notes",
        "ask-me-anything risk-assessment session",
        "the hf and gh abbreviations; key lessons and token economy",
        "API_KEY handling is described in the doc",
    ):
        assert not _flagged(line), line
