"""Queue_Pickup_Janitor WP3: the one done_if_merged fix class and the capped,
cooldowned escalation mail - off by default, fake queue and mail, no network."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from agentflow_loop import janitor_queue_pickup
from agentflow_loop import janitor_queue_pickup_apply as ap
from agentflow_loop import janitor_queue_pickup_facts as facts

from tests_loop.test_janitor_queue_pickup import NEW, row, seams

NOW = datetime(2026, 12, 7, 12, 0)


class Queue:
    """A fake queue: statuses by (repo, file), every mark_done call recorded."""

    def __init__(self, statuses, refuse=None):
        self.statuses = dict(statuses)
        self.refuse = refuse or {}
        self.done = []

    def read_status(self, repo, file):
        return self.statuses.get((repo, file))

    def mark_done(self, repo, file, actor, note, expected):
        assert expected == self.statuses.get((repo, file))      # the status it saw
        if (repo, file) in self.refuse:
            return {"error": self.refuse[(repo, file)]}
        self.done.append((repo, file, actor))
        self.statuses[(repo, file)] = "Done"
        return {"status": "Done"}


class Mail:
    def __init__(self, ok=True):
        self.sent, self.ok = [], ok

    def __call__(self, settings, to, text, topic):
        self.sent.append((to, text, topic))
        return self.ok


def act_seams(queue, mail=None, *, overseer="devin-home-overseer", protected=()):
    return SimpleNamespace(read_status=queue.read_status, mark_done=queue.mark_done,
                           send_mail=mail, overseer=lambda: overseer,
                           is_protected=lambda repo: repo in protected)


def settings(tmp_path, **cfg):
    return SimpleNamespace(state_dir=str(tmp_path), protected=(),
                           janitor={"queue_pickup": {"enabled": True, **cfg}})


def finding(det, file, status="Queued", repo="DemoRepo"):
    data = {"status": status} if det == "merged_still_open" else {}
    return {"detector": det, "repo": repo, "file": file, "reason": f"{det} reason",
            **({"data": data} if data else {})}


def act(tmp_path, findings, queue, mail=None, now=NOW, **cfg):
    st = settings(tmp_path, **cfg)
    return ap.act(st, {"findings": findings}, now, act_seams(queue, mail),
                  facts.Config.from_settings(st))


def test_merged_queued_and_in_progress_rows_close_through_mark_done(tmp_path):
    q = Queue({("DemoRepo", "Q.md"): "Queued", ("DemoRepo", "P.md"): "In progress"})
    acts = act(tmp_path, [finding("merged_still_open", "Q.md"),
                          finding("merged_still_open", "P.md", "In progress")], q, Mail())
    assert [a["action"] for a in acts] == ["done", "done"]
    assert q.done == [("DemoRepo", "Q.md", "devin-home-overseer"),
                      ("DemoRepo", "P.md", "devin-home-overseer")]


def test_an_approved_row_has_no_legal_done_edge_and_is_escalated(tmp_path):
    q, mail = Queue({("DemoRepo", "A.md"): "Approved"}), Mail()
    acts = act(tmp_path, [finding("merged_still_open", "A.md", "Approved")], q, mail)
    assert q.done == []
    assert acts[0]["action"].startswith("report-only (Approved -> Done is not a legal edge)")
    assert acts[0]["action"].endswith("escalated") and len(mail.sent) == 1


def test_a_moved_row_is_a_no_op(tmp_path):
    q, mail = Queue({("DemoRepo", "Q.md"): "Review"}), Mail()
    acts = act(tmp_path, [finding("merged_still_open", "Q.md")], q, mail)
    assert acts[0]["action"] == "no-op (status moved: Queued -> Review)"
    assert q.done == [] and mail.sent == []


def test_a_protected_repo_is_never_written(tmp_path):
    q = Queue({("Secret", "Q.md"): "Queued"})
    st = settings(tmp_path)
    acts = ap.act(st, {"findings": [finding("merged_still_open", "Q.md", repo="Secret")]},
                  NOW, act_seams(q, Mail(), protected=("Secret",)),
                  facts.Config.from_settings(st))
    assert q.done == [] and acts[0]["action"].startswith("report-only (protected repo)")


def test_a_refused_actor_stays_report_only_and_escalates(tmp_path):
    q = Queue({("DemoRepo", "Q.md"): "Queued"},
              refuse={("DemoRepo", "Q.md"): "Review/Blocked -> Done is Robert's call"})
    mail = Mail()
    acts = act(tmp_path, [finding("merged_still_open", "Q.md")], q, mail)
    assert "refused for devin-home-overseer: Review/Blocked -> Done" in acts[0]["action"]
    assert acts[0]["action"].endswith("escalated")
    assert "agentflow queue done DemoRepo Q.md" in mail.sent[0][1]


def test_escalations_go_to_the_overseer_capped_per_pass(tmp_path):
    mail = Mail()
    rows = [finding("approved_held", f"H{i}.md") for i in range(8)]
    acts = act(tmp_path, rows, Queue({}), mail, max_escalations=3)
    assert len(mail.sent) == 3 and {to for to, _, _ in mail.sent} == {"devin-home-overseer"}
    assert [a["action"] for a in acts].count("escalated") == 3
    assert acts[-1]["action"] == "escalation waits (max_escalations 3)"


def test_a_rerun_inside_the_cooldown_sends_nothing_new(tmp_path):
    mail = Mail()
    rows = [finding("in_progress_orphan", "O.md"), finding("no_runner", "R.md")]
    act(tmp_path, rows, Queue({}), mail)
    acts = act(tmp_path, rows, Queue({}), mail, now=NOW + timedelta(hours=2))
    assert len(mail.sent) == 2
    assert {a["action"] for a in acts} == {"escalated earlier (cooldown)"}
    # past the cooldown the same (row, class) mails again
    act(tmp_path, rows, Queue({}), mail, now=NOW + timedelta(hours=25))
    assert len(mail.sent) == 4


def test_a_cooldown_row_does_not_use_up_the_cap(tmp_path):
    mail = Mail()
    act(tmp_path, [finding("no_runner", "A.md")], Queue({}), mail, max_escalations=1)
    acts = act(tmp_path, [finding("no_runner", "A.md"), finding("no_runner", "B.md")],
               Queue({}), mail, now=NOW + timedelta(hours=1), max_escalations=1)
    assert [a["action"] for a in acts] == ["escalated earlier (cooldown)", "escalated"]


def test_a_failed_send_is_not_stamped(tmp_path):
    acts = act(tmp_path, [finding("no_runner", "A.md")], Queue({}), Mail(ok=False))
    assert acts[0]["action"] == "escalation failed (send refused)"
    assert not json.loads((tmp_path / "janitor" / ap.MAIL_STATE).read_text()
                          if (tmp_path / "janitor" / ap.MAIL_STATE).exists() else "{}")


def test_no_overseer_or_no_mail_seam_never_mails(tmp_path):
    st = settings(tmp_path)
    cfg = facts.Config.from_settings(st)
    q = Queue({})
    acts = ap.act(st, {"findings": [finding("no_runner", "A.md")]}, NOW,
                  act_seams(q, Mail(), overseer=""), cfg)
    assert acts[0]["action"] == "escalation off (no overseer to mail)"
    acts = ap.act(st, {"findings": [finding("no_runner", "A.md")]}, NOW,
                  act_seams(q, None), cfg)
    assert acts[0]["action"] == "escalation off (no mail seam)"


def test_queued_waiting_and_not_ours_are_never_acted_on(tmp_path):
    mail = Mail()
    acts = act(tmp_path, [finding("queued_waiting", "W.md"), finding("not_ours", "X.md")],
               Queue({}), mail)
    assert acts == [] and mail.sent == []


def _kind(tmp_path, ctx, apply_on=True):
    st = settings(tmp_path, apply=apply_on)
    q = Queue({("DemoRepo", "M.md"): "Queued"})
    mail = Mail()
    merged = row("M.md", "Queued", branch="feat/m", log=[NEW + "Draft → Queued"])
    sm = SimpleNamespace(queue_pickup=seams(scan=lambda: [merged],
                                            is_merged=lambda r: True),
                         queue_pickup_act=act_seams(q, mail), send_mail=mail)
    out = {"skipped": [], "reported": []}
    janitor_queue_pickup.queue_pickup_kind(st, NOW, sm, out, ctx)
    return q, mail, out


def test_the_kind_applies_only_when_on_and_live(tmp_path):
    q, mail, out = _kind(tmp_path / "a", {"log": True, "dry_run": False})
    assert q.done == [("DemoRepo", "M.md", "devin-home-overseer")]
    assert out["reported"][0].endswith("apply: 1 closed Done, 0 escalated")
    report = json.loads((tmp_path / "a" / "janitor" / "queue_pickup" / "report.json")
                        .read_text())
    assert report["apply"] == "on" and report["actions"][0]["action"] == "done"
    assert "## actions (1)" in (tmp_path / "a" / "janitor" / "queue_pickup" /
                                "report.md").read_text()
    for sub, ctx, on in (("b", {"log": True, "dry_run": True}, True),
                         ("c", {"log": False, "dry_run": False}, True),
                         ("d", {"log": True, "dry_run": False}, False)):
        q, mail, out = _kind(tmp_path / sub, ctx, apply_on=on)
        assert q.done == [] and mail.sent == [] and "apply:" not in out["reported"][0]


def test_the_default_build_writes_no_queue_and_no_mail(tmp_path):
    st = settings(tmp_path)
    report = janitor_queue_pickup.build(st, NOW, seams(scan=list))
    assert report["apply"] == "off" and report["actions"] == []


def test_bad_config_values_keep_their_defaults():
    for bad in (float("inf"), -1, "x", 2.5, 1000):
        cfg = facts.Config.from_settings(SimpleNamespace(janitor={"queue_pickup": {
            "max_escalations": bad}}))
        assert cfg.max_escalations == 5
    for bad in (float("inf"), float("nan"), -1, "x", 0.5, 10_000):
        cfg = facts.Config.from_settings(SimpleNamespace(janitor={"queue_pickup": {
            "mail_cooldown_hours": bad}}))
        assert cfg.mail_cooldown_hours == 24.0
    cfg = facts.Config.from_settings(SimpleNamespace(janitor={"queue_pickup": {
        "max_escalations": 0, "mail_cooldown_hours": 0}}))
    assert cfg.max_escalations == 0 and cfg.mail_cooldown_hours == 24.0  # 0h would never stamp


def test_a_raising_finding_keeps_the_earlier_actions(tmp_path):
    q = Queue({("DemoRepo", "Q.md"): "Queued"})
    acts = act(tmp_path, [finding("merged_still_open", "Q.md"),
                          {"detector": "no_runner"}], q, Mail())
    assert acts[0]["action"] == "done" and acts[1]["action"].startswith("failed (KeyError")


def test_stamps_past_their_cooldown_are_pruned(tmp_path):
    mail = Mail()
    act(tmp_path, [finding("no_runner", "A.md")], Queue({}), mail)
    act(tmp_path, [finding("no_runner", "B.md")], Queue({}), mail,
        now=NOW + timedelta(hours=30))
    stamps = json.loads((tmp_path / "janitor" / ap.MAIL_STATE).read_text())
    assert list(stamps) == ["no_runner:DemoRepo/B.md"]
