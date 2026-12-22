"""The judgment ticket store: emit/dedupe/claim/answer/apply_pending, the
route table, and the always-conservative default (Deterministic_Steward_Core).
"""

from datetime import datetime, timedelta, timezone

from agentflow_loop import steward_tickets as st

NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


def _emit(sd, kind="merge_conflict", ref="#12:b", **kw):
    return st.emit(sd, kind, "R", ref, "which way?", **kw)


# --- emit ----------------------------------------------------------------


def test_emit_writes_the_row_and_the_ledger(tmp_path):
    rec, created = _emit(tmp_path, evidence=["pr:R#12"], now=NOW)
    assert created and rec["status"] == "open"
    assert rec["route"] == "subagent"               # merge_conflict -> review/diff
    # the conservative hold is always option 0 and always the default
    assert rec["options"][0]["action"]["type"] == "hold"
    assert rec["default_option"] == 0
    assert st.dir_for(tmp_path).joinpath(rec["id"] + ".json").is_file()
    ledger = (tmp_path / st.LEDGER_NAME).read_text()
    assert '"emit"' in ledger and rec["id"] in ledger


def test_emit_dedupes_on_kind_repo_ref_while_open(tmp_path):
    first, created1 = _emit(tmp_path, now=NOW)
    second, created2 = _emit(tmp_path, now=NOW + timedelta(minutes=1))
    assert created1 and not created2
    assert second["id"] == first["id"]
    # a different ref is a different ticket
    other, created3 = _emit(tmp_path, ref="#13:c", now=NOW)
    assert created3 and other["id"] != first["id"]


def test_unknown_kinds_and_bad_routes_land_on_robert(tmp_path):
    rec, _ = st.emit(tmp_path, "brand_new_kind", "R", "x", "q?", now=NOW)
    assert rec["route"] == "robert"
    rec2, _ = st.emit(tmp_path, "deploy", "R", "y", "q?", route="bogus",
                      now=NOW)
    assert rec2["route"] == "robert"
    rec3, _ = st.emit(tmp_path, "deploy", "R", "z", "q?", now=NOW)
    assert rec3["route"] == "robert"


def test_deadline_defaults_to_each_routes_window(tmp_path):
    sub, _ = st.emit(tmp_path, "merge_conflict", "R", "a", "q?", now=NOW)
    dev, _ = st.emit(tmp_path, "stall_finding", "R", "b", "q?", now=NOW)
    rob, _ = st.emit(tmp_path, "deploy", "R", "c", "q?", now=NOW)
    assert sub["route"] == "subagent" and dev["route"] == "devin"
    assert rob["route"] == "robert"
    # subagent < devin < robert deadlines
    assert sub["deadline_at"] < dev["deadline_at"] < rob["deadline_at"]


def test_options_are_bounded_and_labelled(tmp_path):
    rec, _ = st.emit(tmp_path, "merge_conflict", "R", "a", "q?",
                     options=[{"label": "yes", "action": {"type": "mail"}},
                              {"label": "", "action": {"type": "mail"}},
                              "junk",
                              {"label": "b", "action": {}},
                              {"label": "c", "action": {"type": "hold"}},
                              {"label": "d", "action": {"type": "hold"}},
                              {"label": "e", "action": {"type": "hold"}}],
                     now=NOW)
    labels = [o["label"] for o in rec["options"]]
    assert labels[0].startswith("hold")
    assert len(labels) <= st.MAX_OPTIONS
    assert "yes" in labels and "" not in labels


# --- claim / answer ---------------------------------------------------------


def test_claim_then_answer(tmp_path):
    rec, _ = _emit(tmp_path, now=NOW)
    rec2, err = st.claim(tmp_path, rec["id"], "devin-tower")
    assert err == "" and rec2["status"] == "claimed"
    rec3, err = st.answer(tmp_path, rec["id"], 0, "devin-tower",
                          note="hold it")
    assert err == "" and rec3["status"] == "answered"
    assert rec3["answer"]["option"] == 0
    assert rec3["answer"]["by"] == "devin-tower"


def test_answer_refuses_bad_options_and_missing_tickets(tmp_path):
    rec, _ = _emit(tmp_path, now=NOW)
    _, err = st.answer(tmp_path, rec["id"], 9, "x")
    assert "out of range" in err
    _, err = st.answer(tmp_path, rec["id"], "z", "x")
    assert "option must be" in err
    _, err = st.answer(tmp_path, "nope", 0, "x")
    assert "no ticket" in err
    # answered tickets cannot be re-answered or claimed
    st.answer(tmp_path, rec["id"], 0, "x")
    _, err = st.answer(tmp_path, rec["id"], 0, "y")
    assert "answered" in err
    _, err = st.claim(tmp_path, rec["id"], "y")
    assert "answered" in err


# --- apply_pending ----------------------------------------------------------


def test_answered_ticket_applies_its_option(tmp_path):
    rec, _ = _emit(tmp_path, now=NOW)
    st.answer(tmp_path, rec["id"], 0, "x", now=NOW)
    out = st.apply_pending(tmp_path, {}, now=NOW + timedelta(minutes=5))
    assert len(out["applied"]) == 1 and not out["errors"]
    done = st._load(st._path(tmp_path, rec["id"]))
    assert done["status"] == "applied"
    assert done["applied"]["option"] == 0


def test_overdue_open_ticket_defaults_to_the_hold(tmp_path):
    rec, _ = _emit(tmp_path, now=NOW)
    late = NOW + timedelta(minutes=st.DEADLINE_MINUTES["subagent"] + 1)
    out = st.apply_pending(tmp_path, {}, now=late)
    assert out["defaulted"] and not out["applied"]
    done = st._load(st._path(tmp_path, rec["id"]))
    assert done["status"] == "defaulted"
    assert done["applied"]["option"] == 0


def test_a_failed_action_keeps_the_ticket_answerable(tmp_path):
    rec, _ = _emit(tmp_path, now=NOW,
                   options=[{"label": "boom",
                             "action": {"type": "resync_branch"}}])
    st.answer(tmp_path, rec["id"], 1, "x", now=NOW)
    calls = []

    def fail(ticket, opt):
        calls.append(ticket["id"])
        return False, "remote moved"

    out = st.apply_pending(tmp_path, {"resync_branch": fail}, now=NOW)
    assert out["errors"] and not out["applied"]
    assert st._load(st._path(tmp_path, rec["id"]))["status"] == "answered"
    # a later pass retries with a working handler
    out2 = st.apply_pending(
        tmp_path, {"resync_branch": lambda t, o: (True, "resynced")},
        now=NOW + timedelta(minutes=5))
    assert len(out2["applied"]) == 1


def test_render_lists_everything(tmp_path):
    rec, _ = _emit(tmp_path, now=NOW, command="agentflow merge R 12 --apply")
    st.answer(tmp_path, rec["id"], 0, "robert", now=NOW)
    text = st.render(st.all_tickets(tmp_path))
    assert rec["id"] in text and "answered" in text
    assert "agentflow merge R 12 --apply" in text
    assert "(default)" in text


# --- ticket_key: the stable stall dedup key -----------------------------------


def test_ticket_key_ignores_counters_durations_and_reasons():
    a = st.ticket_key("stall: dispatch: queue step skipped 3 passes in a row "
                      "(gate) - dispatch starved")
    b = st.ticket_key("stall: dispatch: queue step skipped 41 passes in a row "
                      "(other reason) - dispatch starved")
    assert a == b == "stall:dispatch"
    w1 = st.ticket_key("stall: worktrees: climbing 3 -> 4 -> 5 over 3 passes")
    w2 = st.ticket_key("stall: worktrees: climbing 9 -> 10 -> 11 over 3 passes")
    assert w1 == w2 == "stall:worktrees"
    m1 = st.ticket_key("stall: queue maintenance: a deferred 5 passes in a row")
    m2 = st.ticket_key("stall: queue maintenance: b, c deferred 9 passes in a row")
    assert m1 == m2 == "stall:queue-maintenance"


def test_ticket_key_separates_subjects():
    v1 = st.ticket_key("stall: verify: request req-1 open 50 min - past its 45 min TTL")
    v1b = st.ticket_key("stall: verify: request req-1 open 90 min - past its 45 min TTL")
    v2 = st.ticket_key("stall: verify: request req-2 open 50 min - past its 45 min TTL")
    assert v1 == v1b == "stall:verify:req-1"
    assert v2 == "stall:verify:req-2" and v1 != v2
    p1 = st.ticket_key("stall: queue-push: RepoA has 2 unpushed status commit(s), oldest 30 min")
    p2 = st.ticket_key("stall: queue-push: RepoB has 2 unpushed status commit(s), oldest 30 min")
    assert p1 == "stall:queue-push:RepoA" and p1 != p2
    assert st.ticket_key("stall: inbox: 3 triggers") != st.ticket_key("stall: dispatch: x")


def test_ticket_key_unshaped_findings_still_mask_digits():
    assert st.ticket_key("something odd 7 times") == st.ticket_key("something odd 99 times")
    assert st.ticket_key("something odd") != st.ticket_key("another thing")


# --- emit updates an existing open ticket in place ------------------------------


def test_reemit_updates_in_place_without_a_new_ledger_line(tmp_path):
    first, created = st.emit(tmp_path, "stall_finding", "", "stall:dispatch",
                             "skipped 3 passes", evidence=["skipped 3"], now=NOW)
    assert created and first["seen_count"] == 1 and first["last_seen"]
    ledger_before = (tmp_path / st.LEDGER_NAME).read_text()
    later = NOW + timedelta(minutes=5)
    second, created2 = st.emit(tmp_path, "stall_finding", "", "stall:dispatch",
                               "skipped 4 passes", evidence=["skipped 4"],
                               now=later)
    assert not created2 and second["id"] == first["id"]
    assert (tmp_path / st.LEDGER_NAME).read_text() == ledger_before
    assert len(st.all_tickets(tmp_path)) == 1
    disk = st._load(st._path(tmp_path, first["id"]))
    assert disk["seen_count"] == 2 and disk["last_seen"] == st._iso(later)
    assert disk["question"] == "skipped 4 passes" and disk["evidence"] == ["skipped 4"]
    assert disk["created_at"] == first["created_at"]
    assert disk["deadline_at"] == first["deadline_at"]


def test_reopen_after_resolution_creates_a_new_ticket(tmp_path):
    first, _ = st.emit(tmp_path, "stall_finding", "", "stall:dispatch", "q", now=NOW)
    st.answer(tmp_path, first["id"], 0, "x", now=NOW)
    st.apply_pending(tmp_path, {}, now=NOW)
    again, created = st.emit(tmp_path, "stall_finding", "", "stall:dispatch", "q",
                             now=NOW + timedelta(minutes=9))
    assert created and again["id"] != first["id"] and again["seen_count"] == 1
