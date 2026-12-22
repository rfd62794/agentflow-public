from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from agentflow_board import model, proposals, scan

TODAY = date(2026, 9, 21)


def make(tmp_path: Path, projects: str, extra: str = "") -> model.Board:
    p = tmp_path / "projects.yaml"
    p.write_text(f"stale_days: 14\nwip_limit: 2\n{extra}projects:\n{projects}", encoding="utf-8")
    return model.Board.load(p)


def result_for(board, days=None, strays=(), remote=None):
    rows = []
    for p in board.projects():
        health = None
        if days is not None and p.path:
            health = scan.Health(exists=True, last_commit=datetime.now(timezone.utc) - timedelta(days=days))
        rows.append(scan.Row(p, health))
    return scan.ScanResult(rows, [], list(strays), [], remote or {}, True)


def test_idle_active_project_gets_a_park_proposal(tmp_path):
    b = make(tmp_path, "  - {name: Alpha, tier: active, path: C:/x/Alpha}\n")
    [p] = proposals.find(b, result_for(b, days=45), declined=set())
    assert p.kind == "park" and p.project == "Alpha" and "45 days" in p.text


def test_fresh_active_project_gets_nothing(tmp_path):
    b = make(tmp_path, "  - {name: Alpha, tier: active, path: C:/x/Alpha}\n")
    assert proposals.find(b, result_for(b, days=2), declined=set()) == []


def test_untriaged_suggestions(tmp_path):
    b = make(tmp_path, "  - {name: Old, tier: untriaged, path: C:/x/Old}\n"
                       "  - {name: Arch, tier: untriaged, repo: me/Arch}\n"
                       "  - {name: New, tier: untriaged, path: C:/x/New}\n")
    res = result_for(b, days=120, remote={"me/arch": scan.RemoteRepo("me/Arch", archived=True)})
    res.rows[2].health.last_commit = datetime.now(timezone.utc)      # New is fresh
    found = {p.project: p for p in proposals.find(b, res, declined=set())}
    assert found["Old"].suggestion == "parked"
    assert found["Arch"].suggestion == "archived"
    assert found["New"].suggestion == "" and "parked or active" in found["New"].text


def test_archived_with_a_local_clone_proposes_cold_storage(tmp_path):
    b = make(tmp_path, "  - {name: Arch, tier: archived, path: C:/x/Arch, repo: me/Arch}\n")
    [p] = proposals.find(b, result_for(b, days=300), declined=set())
    assert p.kind == "cold" and "cold storage" in p.text


def test_stray_plain_folder_proposes_ignore_never_delete(tmp_path):
    b = make(tmp_path, "  - {name: A, tier: done, repo: me/A}\n")
    [p] = proposals.find(b, result_for(b, strays=[Path("C:/ws/loose")]), declined=set())
    assert p.kind == "stray" and "ignore" in p.text and "delete" not in p.text.lower()


def test_over_the_wip_limit_asks_which_to_park(tmp_path):
    b = make(tmp_path, "".join(f"  - {{name: A{i}, tier: active}}\n" for i in range(3)))
    kinds = [p.kind for p in proposals.find(b, result_for(b), declined=set())]
    assert kinds == ["wip"]


def test_declined_proposals_are_not_asked_again(tmp_path):
    b = make(tmp_path, "  - {name: Alpha, tier: active, path: C:/x/Alpha}\n")
    assert proposals.find(b, result_for(b, days=45), declined={"park:Alpha"}) == []


def test_numbers_are_stable_across_runs(tmp_path):
    state = tmp_path / "board-proposals.json"
    a = proposals.Proposal("park:A", "park", "A", "park A?")
    c = proposals.Proposal("park:C", "park", "C", "park C?")
    first = proposals.number([a, c], state)
    second = proposals.number([c], state)
    assert dict((p.key, l) for l, p in first)["park:C"] == dict((p.key, l) for l, p in second)["park:C"]
    assert [l for l, _ in first] == ["P1", "P2"]


def test_parse_replies():
    assert proposals.parse("yes P3") == ("yes", "P3", None)
    assert proposals.parse("no p12") == ("no", "P12", None)
    assert proposals.parse("tier P2 parked") == ("tier", "P2", "parked")
    assert proposals.parse("retry 3") is None


def test_answers_edit_only_the_board_and_remember_a_no(tmp_path):
    b = make(tmp_path, "  - {name: Alpha, tier: active, path: C:/x/Alpha}\n"
                       "  - {name: New, tier: untriaged, path: C:/x/New}\n")
    declined = tmp_path / "declined.json"
    labelled = proposals.number(proposals.find(b, result_for(b, days=45), declined=set()), tmp_path / "n.json")
    park = next(l for l, p in labelled if p.kind == "park")
    triage = next(l for l, p in labelled if p.kind == "triage")
    assert "parked" in proposals.answer(b, labelled, "yes", park, None, declined, TODAY)
    assert b.project("Alpha").tier == "parked"
    assert "active" in proposals.answer(b, labelled, "tier", triage, "active", declined, TODAY)
    assert b.project("New").tier == "active"
    sub = tmp_path / "second"
    sub.mkdir()
    b2 = make(sub, "  - {name: Z, tier: active, path: C:/x/Z}\n")
    lab2 = proposals.number(proposals.find(b2, result_for(b2, days=45), declined=set()), tmp_path / "n2.json")
    assert "won't ask" in proposals.answer(b2, lab2, "no", lab2[0][0], None, declined, TODAY)
    assert "park:Z" in proposals.load_declined(declined, TODAY)
    assert "park:Z" not in proposals.load_declined(declined, TODAY + timedelta(days=31))


def test_unknown_label_is_reported(tmp_path):
    b = make(tmp_path, "  - {name: Alpha, tier: active}\n")
    assert "no such proposal" in proposals.answer(b, [], "yes", "P9", None, tmp_path / "d.json", TODAY)
