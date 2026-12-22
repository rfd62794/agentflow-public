"""agentflow cloud-watch: every lane through injected seams - no gh, tailscale, verify or hub."""

import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_loop import cloud_watch as cw, merge_ready
from agentflow_loop import review_step
from directive_queue_mcp import mailbox_client

NOW = datetime(2026, 9, 24, 15, 0, tzinfo=timezone.utc)
SLUG = "rfd62794/AgentFlow"
PEER = {"install": "claude-cloud", "tailscale_ip": "100.64.10.3", "hostname": "cloud-claude"}


def pr(n, branch="claude/x", sha=None, draft=False, base="main", body=""):
    return {"number": n, "title": f"PR {n}", "headRefName": branch,
            "headRefOid": sha or f"{n:040d}", "baseRefName": base, "isDraft": draft, "body": body}


def incomplete(head, **flags):
    rep = SimpleNamespace(head=head, safe=False, failures=[], reasons=[], line="",
                          timed_out=False, queue_timeout=False, resource_kill=False,
                          verify_error="", no_declared_suite=False)
    for key, value in flags.items():
        setattr(rep, key, value)
    if rep.timed_out:
        rep.reasons = ["timed out"]
    elif rep.queue_timeout:
        rep.reasons = ["queue timeout"]
    return rep


def timeout_verify(fake):
    def verify(branch, base, sha=None):
        p = next(p for p in fake.prs if p["headRefName"] == branch)
        fake.verified.append(branch)
        return incomplete(p["headRefOid"], timed_out=True)
    return verify


class Fake:
    """The seams: records every write, answers every read from the fields below."""

    def __init__(self, prs=(), files=None, diffs=None, comments=None, safe=True, online=True,
                 tailscale=True, notes=None, note_text=None, mail=(), hub_up=True, gh_ok=True,
                 slug=SLUG):
        self.prs, self.files, self.diffs = list(prs), files or {}, diffs or {}
        self.comments_on = comments or {}
        self.safe, self.online, self.tailscale, self.hub_up = safe, online, tailscale, hub_up
        self.notes, self.note_text, self.mail = notes or {}, note_text or {}, list(mail)
        self.gh_ok, self._slug = gh_ok, slug
        self.verified, self.commented, self.merged = [], [], []
        self.put, self.told, self.sent, self.briefs = [], [], [], []
        self.topics = []

    def slug(self, repo):
        return self._slug

    def gh(self, *args):
        if not self.gh_ok:
            return None
        if args[:2] == ("pr", "list"):
            return json.dumps(self.prs)
        n = int(args[2]) if len(args) > 2 and args[2].isdigit() else None
        if args[:2] == ("pr", "view"):
            head = next(p["headRefOid"] for p in self.prs if p["number"] == n)
            return json.dumps({"headRefOid": head,
                               "files": [{"path": f} for f in self.files.get(n, ["a.py"])],
                               "comments": [{"body": b} for b in self.comments_on.get(n, [])]})
        if args[:2] == ("pr", "diff"):
            return self.diffs.get(n, "+x = 1\n")
        if args[:2] == ("pr", "comment"):
            self.commented.append((n, args[args.index("--body") + 1]))
            return ""
        if args[:2] == ("pr", "merge"):
            self.merged.append((n, args[args.index("--match-head-commit") + 1]))
            return ""
        raise AssertionError(f"unexpected gh {args}")

    def verify(self, branch, base, sha=None):
        p = next(p for p in self.prs if p["headRefName"] == branch)
        self.verified.append(branch)
        return SimpleNamespace(head=p["headRefOid"], safe=self.safe, failures=[] if self.safe else ["t::x"],
                               reasons=[] if self.safe else ["1 failed"],
                               line=f"safe-merge: verified {p['headRefOid'][:7]} - 10 passed" if self.safe else "")

    def render(self, rep):
        return rep.line or "NOT SAFE"

    def tailscale_status(self):
        if not self.tailscale:
            return None
        node = {"HostName": "cloud-claude", "TailscaleIPs": ["100.64.10.3"], "Online": True}
        return {"Peer": {"k": node}} if self.online else {"Peer": {}}

    def put_note(self, slug, path, text):
        self.put.append(path)
        return True

    def notify(self, text):
        self.told.append(text)

    def snapshot(self, repo):
        return {"notes": dict(self.notes), "inflight": []}

    def show_note(self, repo, name):
        return self.note_text.get(name, "")

    def read_mail(self, name, since):
        if not self.hub_up:
            raise RuntimeError("hub unreachable")
        return [m for m in self.mail if mailbox_client.is_new(m, since)]

    def send_mail(self, to, text, topic=""):
        if not self.hub_up:
            raise RuntimeError("hub unreachable")
        self.sent.append((to, text))
        self.topics.append(topic)

    def brief(self, text):
        self.briefs.append(text)


def st(tmp_path, peer=PEER):
    return SimpleNamespace(state_dir=tmp_path / "state", reviews=tmp_path / "reviews",
                           collective={"cloud_peer": peer} if peer else {})


def reviewed(tmp_path, n=7, branch="claude/x", repo_root=None):
    """A reviewer's stored verdict for PR n's head, where `beat(tmp_path, ...)` reads it."""
    sha = f"{n:040d}"
    review_step.save_verdict(tmp_path / "reviews", (repo_root or tmp_path).name, branch, sha,
                             {"verdict": "MERGE", "sha": sha})


def beat(tmp_path, fake, *, dry=False, now=NOW, settings=None):
    return cw.beat(settings or st(tmp_path), tmp_path, seams=fake, dry_run=dry, now=now)


def test_cloud_prs_are_claude_branches_or_carry_the_assignee_line():
    assert cw.is_cloud_pr(pr(1, "claude/mailbox"))
    assert cw.is_cloud_pr(pr(2, "directive/x", body="Why\n\nassignee: claude-cloud\n"))
    assert not cw.is_cloud_pr(pr(3, "directive/x", body="for claude-cloud later"))
    assert not cw.is_cloud_pr(pr(4, "fix/relay"))


def test_a_head_is_verified_once_and_commented_once(tmp_path):
    fake = Fake(prs=[pr(7), pr(8, "fix/other")])
    beat(tmp_path, fake)
    assert fake.verified == ["claude/x"]                        # the non-cloud PR is ignored
    assert [n for n, _ in fake.commented] == [7] and "safe-merge" in fake.commented[0][1]
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))
    assert fake.verified == ["claude/x"] and len(fake.commented) == 1
    fake.prs[0]["headRefOid"] = "f" * 40                        # a push: the new head is new
    beat(tmp_path, fake, now=NOW + timedelta(minutes=20))
    assert fake.verified == ["claude/x", "claude/x"] and len(fake.commented) == 2


def test_one_verify_per_beat(tmp_path):
    fake = Fake(prs=[pr(7, "claude/a", draft=True), pr(9, "claude/b")])
    beat(tmp_path, fake)
    assert fake.verified == ["claude/a"]                        # drafts are verified too
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))
    assert fake.verified == ["claude/a", "claude/b"]


@pytest.mark.parametrize("flags,kind", [
    ({"timed_out": True}, "timeout"),
    ({"queue_timeout": True}, "queue_timeout"),
    ({"resource_kill": True}, "resource_kill"),
    ({"reasons": ["runner crashed: OSError: boom"]}, "error"),
    ({}, "error"),
])
def test_verify_attempt_kind_covers_timeout_queue_timeout_and_no_verdict(flags, kind):
    assert cw.verify_failure_kind(incomplete("x", **flags)) == kind


def test_timeout_attempts_retry_until_the_named_cap_then_skip(tmp_path):
    sha = pr(7)["headRefOid"]
    fake = Fake(prs=[pr(7)])
    fake.verify = timeout_verify(fake)
    beat(tmp_path, fake)
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))
    assert fake.verified == ["claude/x"] * cw.VERIFY_TIMEOUT_RETRY_CAP
    b = beat(tmp_path, fake, now=NOW + timedelta(minutes=20))
    assert len(fake.verified) == cw.VERIFY_TIMEOUT_RETRY_CAP
    facts = cw.load_facts(tmp_path / "state")
    rec = facts.verify_attempts[(SLUG, sha)]
    assert (rec["kind"], rec["attempts"]) == ("timeout", cw.VERIFY_TIMEOUT_RETRY_CAP)
    assert facts.verified == {}
    assert any(f"capped after {cw.VERIFY_TIMEOUT_RETRY_CAP} timeout attempts" in s.why
               and sha[:7] in s.why and "VERIFY_TIMEOUT_RETRY_CAP" in s.why
               for s in b.steps if s.lane == "verify")


def test_returned_not_safe_records_verified_and_never_counts_an_attempt(tmp_path):
    sha = pr(7)["headRefOid"]
    fake = Fake(prs=[pr(7)], safe=False)
    beat(tmp_path, fake)
    facts = cw.load_facts(tmp_path / "state")
    assert sha in facts.verified and facts.verified[sha]["safe"] is False
    assert facts.verify_attempts == {}
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))
    assert fake.verified == ["claude/x"]


def test_a_moved_head_is_a_new_sha_even_when_the_old_one_is_capped(tmp_path):
    fake = Fake(prs=[pr(7)])
    normal_verify = fake.verify
    fake.verify = timeout_verify(fake)
    beat(tmp_path, fake)
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))
    new_sha = "f" * 40
    fake.prs[0]["headRefOid"] = new_sha
    fake.verify = normal_verify
    beat(tmp_path, fake, now=NOW + timedelta(minutes=20))
    facts = cw.load_facts(tmp_path / "state")
    assert new_sha in facts.verified
    assert fake.verified == ["claude/x"] * (cw.VERIFY_TIMEOUT_RETRY_CAP + 1)


def test_a_killed_verify_attempt_is_recorded_and_the_second_kill_skips(tmp_path):
    sha = pr(7)["headRefOid"]
    state = tmp_path / "state"
    state.mkdir()
    first = {"fact": "verify_attempt", "kind": "killed", "repo": SLUG, "sha": sha,
             "branch": "claude/x", "pr": 7, "attempts": 1, "at": NOW.isoformat()}
    (state / cw.LOG).write_text(json.dumps(first, sort_keys=True) + "\n", encoding="utf-8")
    cw.save_state(state, {"verify_pending": {
        "repo": SLUG, "sha": sha, "branch": "claude/x", "pr": 7,
        "pid": 0, "proc_started": None, "at": NOW.isoformat()}})
    fake = Fake(prs=[pr(7)])
    b = beat(tmp_path, fake)
    assert fake.verified == []
    facts = cw.load_facts(state)
    rec = facts.verify_attempts[(SLUG, sha)]
    assert (rec["kind"], rec["attempts"]) == ("killed", cw.VERIFY_TIMEOUT_RETRY_CAP)
    assert any("recorded killed attempt" in s.action for s in b.steps if s.lane == "verify")
    assert any(f"capped after {cw.VERIFY_TIMEOUT_RETRY_CAP} killed attempts" in s.why
               and sha[:7] in s.why for s in b.steps if s.lane == "verify")


def test_a_live_pending_verify_is_not_settled_or_duplicated(tmp_path):
    sha = pr(7)["headRefOid"]
    state = tmp_path / "state"
    cw.save_state(state, {"verify_pending": {
        "repo": SLUG, "sha": sha, "branch": "claude/x", "pr": 7,
        "pid": os.getpid(), "proc_started": None, "at": NOW.isoformat()}})
    fake = Fake(prs=[pr(7)])
    b = beat(tmp_path, fake)
    assert fake.verified == []
    assert cw.load_facts(state).verify_attempts == {}
    assert any("still running" in s.why for s in b.steps if s.lane == "verify")
    assert "verify_pending" in cw.load_state(state)


def test_a_raising_verify_records_an_error_attempt_without_a_verdict(tmp_path):
    sha = pr(7)["headRefOid"]
    fake = Fake(prs=[pr(7)])

    def verify(branch, base, sha=None):
        fake.verified.append(branch)
        raise RuntimeError("boom")

    fake.verify = verify
    b = beat(tmp_path, fake)
    facts = cw.load_facts(tmp_path / "state")
    rec = facts.verify_attempts[(SLUG, sha)]
    assert (rec["kind"], rec["attempts"]) == ("error", 1)
    assert facts.verified == {}
    assert any("verify raised RuntimeError" in s.why for s in b.steps if s.lane == "verify")


@pytest.mark.parametrize("raises", [True, False])
def test_errors_cool_down_and_a_good_head_is_retried_afterwards(tmp_path, raises):
    sha = pr(7)["headRefOid"]
    fake = Fake(prs=[pr(7)])
    normal_verify = fake.verify

    def verify(branch, base, sha=None):
        fake.verified.append(branch)
        if raises:
            raise RuntimeError("boom")
        return incomplete(sha, reasons=["runner crashed: OSError: boom"])

    fake.verify = verify
    cap, cool = cw.VERIFY_TIMEOUT_RETRY_CAP, cw.VERIFY_RETRY_COOLDOWN
    step = timedelta(minutes=10)
    for i in range(cap + 2):
        b = beat(tmp_path, fake, now=NOW + step * i)
    assert len(fake.verified) == cap
    assert any(f"{cap} error attempts" in s.why and "VERIFY_RETRY_COOLDOWN" in s.why
               for s in b.steps if s.lane == "verify")

    later = NOW + step * cap + cool          # still failing: one retry per window
    beat(tmp_path, fake, now=later)
    beat(tmp_path, fake, now=later + step)
    assert len(fake.verified) == cap + 1

    fake.verify = normal_verify              # the transient fault is gone
    beat(tmp_path, fake, now=later + cool)
    assert len(fake.verified) == cap + 2
    assert cw.load_facts(tmp_path / "state").verified[sha]["safe"] is True


@pytest.mark.parametrize("flag", ["queue_timeout", "resource_kill"])
def test_a_busy_machine_cools_down_and_the_head_is_retried_afterwards(tmp_path, flag):
    sha = pr(7)["headRefOid"]
    fake = Fake(prs=[pr(7)])
    normal_verify = fake.verify

    def verify(branch, base, sha=None):
        fake.verified.append(branch)
        return incomplete(sha, **{flag: True, "reasons": ["machine pressure"]})

    fake.verify = verify
    cap, step = cw.VERIFY_TIMEOUT_RETRY_CAP, timedelta(minutes=10)
    for i in range(cap + 2):
        b = beat(tmp_path, fake, now=NOW + step * i)
    assert len(fake.verified) == cap
    assert any(f"{cap} {flag} attempts" in s.why and "VERIFY_RETRY_COOLDOWN" in s.why
               for s in b.steps if s.lane == "verify")

    fake.verify = normal_verify
    beat(tmp_path, fake, now=NOW + step * cap + cw.VERIFY_RETRY_COOLDOWN)
    assert len(fake.verified) == cap + 1
    assert cw.load_facts(tmp_path / "state").verified[sha]["safe"] is True


def test_the_timeout_cap_does_not_expire(tmp_path):
    fake = Fake(prs=[pr(7)])
    fake.verify = timeout_verify(fake)
    for i in range(cw.VERIFY_TIMEOUT_RETRY_CAP):
        beat(tmp_path, fake, now=NOW + timedelta(minutes=10 * i))
    beat(tmp_path, fake, now=NOW + timedelta(days=30))
    assert len(fake.verified) == cw.VERIFY_TIMEOUT_RETRY_CAP


@pytest.mark.parametrize("flags", [
    {"no_declared_suite": True, "reasons": ["no declared test command"]},
    {"verify_error": "no tests collected", "reasons": ["verify-error: no tests collected"]},
])
def test_a_returned_report_without_a_suite_verdict_still_records_verified(tmp_path, flags):
    sha = pr(7)["headRefOid"]
    fake = Fake(prs=[pr(7)], safe=False)
    normal_verify = fake.verify

    def verify(branch, base, sha=None):
        rep = normal_verify(branch, base)
        for key, value in flags.items():
            setattr(rep, key, value)
        return rep

    fake.verify = verify
    beat(tmp_path, fake)
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))
    facts = cw.load_facts(tmp_path / "state")
    assert sha in facts.verified and facts.verify_attempts == {}
    assert fake.verified == ["claude/x"]


def test_a_verified_safe_pr_merges_at_its_verified_head_and_mails_the_cloud(tmp_path):
    fake = Fake(prs=[pr(7)])
    reviewed(tmp_path)
    beat(tmp_path, fake)                                       # verify + merge in one beat
    assert fake.merged == [(7, "0" * 39 + "7")]
    assert fake.sent and fake.sent[0][0] == "claude-cloud" and "merged #7" in fake.sent[0][1]
    assert any("merged" in b for b in fake.briefs)
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))
    assert len(fake.merged) == 1


def test_a_green_verify_alone_never_merges_a_cloud_pr(tmp_path):
    fake = Fake(prs=[pr(7)])
    beat(tmp_path, fake)
    assert fake.verified and fake.merged == []
    assert any("no stored review verdict" in b for b in fake.briefs)


def test_the_merge_tools_own_defer_note_does_not_hold_a_cloud_pr(tmp_path):
    note = ("needs-robert: no stored review verdict for this head\n\n"
            "Posted by `agentflow merge` as devin-overseer.\n")
    fake = Fake(prs=[pr(7)], comments={7: [note]})
    reviewed(tmp_path)
    beat(tmp_path, fake)
    assert [n for n, _ in fake.merged] == [7]


class _AuthoredFake(Fake):
    """Fake whose PR view carries comment authors and the PR author."""

    def __init__(self, *a, authored=None, **kw):
        super().__init__(*a, **kw)
        self.authored = authored or {}

    def gh(self, *args):
        out = super().gh(*args)
        if args[:2] == ("pr", "view"):
            v = json.loads(out)
            v["author"] = {"login": "rfd62794"}
            v["comments"] = [{"body": b, "author": {"login": who}}
                             for b, who in self.authored.get(int(args[2]), [])]
            return json.dumps(v)
        return out


def _built_by_devin(repo, branch="claude/x"):
    """A queue row naming `branch`, built by `devin` - the only builder a
    hold-clear trusts."""
    d = repo / "docs" / "directives"
    d.mkdir(parents=True, exist_ok=True)
    (d / "Demo_Directive.md").write_text(
        "# Demo\n\n<!-- queue:start -->\n## Queue\n\n| Field | Value |\n|---|---|\n"
        f"| Status | Review |\n| Branch | {branch} |\n\n**Status log**\n"
        "- 2026-12-13 10:00 · devin · In progress → Review — built\n"
        "<!-- queue:end -->\n", encoding="utf-8")


def test_the_merge_lane_reads_a_hold_clear_as_the_gate_does(tmp_path):
    """cloud-watch's merge lane asks merge_hold_clear: a signed clear pinned to
    the head lifts a signed agent hold - never Robert's unsigned one. Every
    login is rfd62794; the builder is the queue row's `devin`."""
    sha = f"{7:040d}"
    trusted = st(tmp_path)
    trusted.accounts = {"robert": {"github": "rfd62794"}}
    clear = (f"hold-clear: superseded at {sha[:12]}\ncleared-by: claude-duet-overseer",
             "rfd62794")
    agent = ("needs-robert: look\nheld-by: claude-reviewer", "rfd62794")
    fake = _AuthoredFake(prs=[pr(7)], authored={7: [agent, clear]})
    _built_by_devin(tmp_path)
    reviewed(tmp_path)
    beat(tmp_path, fake, settings=trusted)
    assert [n for n, _ in fake.merged] == [7]
    other = tmp_path / "b"
    trusted.state_dir, trusted.reviews = other / "state", other / "reviews"
    fake = _AuthoredFake(prs=[pr(7)], authored={7: [("needs-robert: mine", "rfd62794"),
                                                    clear]})
    _built_by_devin(other)
    reviewed(other)
    b = beat(other, fake, settings=trusted)
    assert fake.merged == []
    assert any("needs-robert" in s.why for s in b.steps if s.lane == "merge")
    # the builder signing a longer name of its family clears nothing either
    third = tmp_path / "c"
    trusted.state_dir, trusted.reviews = third / "state", third / "reviews"
    own = (f"hold-clear: superseded at {sha[:12]}\ncleared-by: devin-tower-overseer",
           "rfd62794")
    fake = _AuthoredFake(prs=[pr(7)], authored={7: [agent, own]})
    _built_by_devin(third)
    reviewed(third)
    beat(third, fake, settings=trusted)
    assert fake.merged == []


def test_drafts_and_unsafe_verifies_never_merge(tmp_path):
    fake = Fake(prs=[pr(7, draft=True)])
    beat(tmp_path, fake)
    assert fake.verified and fake.merged == []
    fake = Fake(prs=[pr(8)], safe=False)
    beat(tmp_path / "b", fake, settings=st(tmp_path / "b"))
    assert fake.merged == [] and any("waits for Robert" in b for b in fake.briefs)


@pytest.mark.parametrize("files,diff,comments,why", [
    (["packages/web/static/app.js"], "", [], "web"),
    (["docs/art/cover.png"], "", [], "image"),
    (["docs/logo.svg"], "", [], "image"),
    (["packages/devin/devin_rules.json"], "", [], "allow-list"),
    (["packages/queue/directive_queue_mcp/runner.py"], "+DEVIN_ALLOW_RULES += ['x']\n", [], "DEVIN_ALLOW_RULES"),
    (["a.py"], "", ["needs-robert: allow-list"], "needs-robert"),
    (["uv.lock"], "", [], "dependencies"),
])
def test_each_hold_keeps_a_verified_pr_for_robert(tmp_path, files, diff, comments, why):
    fake = Fake(prs=[pr(7)], files={7: files}, diffs={7: diff}, comments={7: comments})
    b = beat(tmp_path, fake)
    assert fake.merged == []
    held = [s.why for s in b.steps if s.lane == "merge"]
    assert held and why in held[0]
    assert any("waits for Robert" in x for x in fake.briefs)
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))
    assert sum("waits for Robert" in x for x in fake.briefs) == 1    # listed once per head


def test_peer_merge_false_verifies_and_comments_but_never_merges(tmp_path):
    """The Tower's review-only posture (the Cloud_Claude_Tower directive): a peer
    spec with merge = false still verifies the head and comments it once, and the
    merge lane never runs - --why names the peer and the flag."""
    peer = dict(PEER, merge=False)
    fake = Fake(prs=[pr(7)])
    b = beat(tmp_path, fake, settings=st(tmp_path, peer=peer))
    assert fake.verified == ["claude/x"] and fake.merged == []
    assert [n for n, _ in fake.commented] == [7]
    merge = [s for s in b.steps if s.lane == "merge"]
    assert merge and merge[0].action == "off"
    assert "merge = false" in merge[0].why and "cloud-claude" in merge[0].why
    assert "merge" in cw.render(b, why=True)
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10),
         settings=st(tmp_path, peer=peer))
    assert fake.merged == [] and fake.sent == []          # no merge, no mail


def test_the_peers_list_entry_also_carries_the_merge_flag(tmp_path):
    settings = SimpleNamespace(state_dir=tmp_path / "state",
                               collective={"peers": [dict(PEER, merge=False)]})
    fake = Fake(prs=[pr(7)])
    beat(tmp_path, fake, settings=settings)
    assert fake.verified and fake.merged == []


def test_cloud_peer_matches_claude_cloud_prefix_and_prefers_the_exact_name():
    tower = {"install": "claude-cloud-tower", "hostname": "t", "merge": False}
    lap = {"install": "claude-cloud", "hostname": "l"}
    other = {"install": "claude-cloud-x"}
    def get(*peers):
        return cw.cloud_peer(SimpleNamespace(collective={"peers": list(peers)}))
    assert get({"install": "towera"}, tower) is tower           # prefix match
    assert get(tower, lap) is lap and get(other, tower, lap) is lap  # exact wins
    assert get(other, tower) is other                              # else the first
    assert get({"install": "claude-clouds"}, {"install": None}, "x") is None
    assert get(lap) is lap                                         # the existing exact name


def test_a_prefix_matched_peer_with_merge_false_never_merges(tmp_path):
    """The reviewed fail-open: peers entry install = claude-cloud-tower + merge = false
    used to resolve peer = {} and merge anyway."""
    peer = {"install": "claude-cloud-tower", "hostname": "cloud-claude-tower", "merge": False}
    settings = SimpleNamespace(state_dir=tmp_path / "state", collective={"peers": [peer]})
    fake = Fake(prs=[pr(7)])
    b = beat(tmp_path, fake, settings=settings)
    assert fake.verified == ["claude/x"] and fake.merged == []
    assert [s.action for s in b.steps if s.lane == "merge"] == ["off"]


@pytest.mark.parametrize("bad", ["false", "no", "False", 0, 1, None, ["x"], {}, "true"])
def test_a_non_boolean_merge_value_fails_closed(tmp_path, bad):
    peer = dict(PEER, merge=bad)
    fake = Fake(prs=[pr(7)])
    b = beat(tmp_path, fake, settings=st(tmp_path, peer=peer))
    assert fake.verified == ["claude/x"] and fake.merged == []
    why = next(s.why for s in b.steps if s.lane == "merge")
    assert "is not a boolean" in why and "merge = " in why


def test_merge_true_still_merges_and_an_absent_peer_keeps_the_old_default(tmp_path):
    fake = Fake(prs=[pr(7)])
    reviewed(tmp_path)
    beat(tmp_path, fake, settings=st(tmp_path, peer=dict(PEER, merge=True)))
    assert [n for n, _ in fake.merged] == [7]
    assert cw.merge_enabled(None) and cw.merge_enabled({}) and cw.merge_enabled(PEER)
    assert not cw.merge_enabled(dict(PEER, merge="false"))
    assert cw.merge_problem(dict(PEER, merge=False)) is None
    assert cw.merge_problem(dict(PEER, merge=["a"])) == "merge = list is not a boolean (use true or false)"
    absent = Fake(prs=[pr(7)])                                     # no peer at all
    reviewed(tmp_path / "b")
    beat(tmp_path / "b", absent, settings=st(tmp_path / "b", peer=None))
    assert [n for n, _ in absent.merged] == [7]


def test_assignee_lines_name_any_claude_cloud_actor():
    """The Tower gets its own claude-cloud actor (a distinct name); its PRs still
    count as cloud PRs through the assignee line, as do the laptop's."""
    assert cw.is_cloud_pr(pr(1, "directive/x", body="assignee: claude-cloud-tower\n"))
    assert cw.is_cloud_pr(pr(2, "directive/x", body="assignee: claude-cloud\n"))
    assert not cw.is_cloud_pr(pr(3, "directive/x", body="assignee: claude\n"))
    assert not cw.is_cloud_pr(pr(4, "directive/x", body="assignee: devin-cloud\n"))


def test_mail_follows_the_configured_peers_install_name(tmp_path):
    """A peer named claude-cloud-tower: its mail surfaces, answers go back to it,
    and the send ledger keys on it - never the laptop's literal claude-cloud."""
    peer = dict(PEER, install="claude-cloud-tower")
    settings = st(tmp_path, peer=peer)
    fake = Fake(prs=[pr(7, draft=True)], notes={})
    beat(tmp_path, fake, settings=settings)                        # verifies #7
    fake.mail = [{"id": 9, "from": "claude-cloud-tower", "text": "is #7 green?"},
                 {"id": 10, "from": "claude-cloud", "text": "not the peer"}]
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10), settings=settings)
    assert fake.sent and fake.sent[0][0] == "claude-cloud-tower"
    assert len(fake.sent) == 1                                     # not the other actor
    assert "not the peer" not in "\n".join(fake.briefs)


def test_the_mailbox_and_note_names_follow_the_install(tmp_path):
    """local_box/local_tags: tower-b reads robert-claude-tower's box and For:
    tower notes; an unresolvable install keeps the laptop's own fallback."""
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n')
    s = SimpleNamespace(source=cfg)
    assert cw.local_box(s) == "robert-claude-tower"
    assert cw.local_tags(s) == {"tower-b", "tower"}
    s2 = SimpleNamespace(source=tmp_path / "missing.toml")
    assert cw.local_box(s2) == "robert-claude"            # human_actor's bare fallback
    s3 = SimpleNamespace()
    assert cw.local_box(s3) == "robert-claude" and cw.local_tags(s3) == {"laptop"}


def test_notes_for_this_installs_own_names_surface(tmp_path):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text('[install]\nname = "tower-b"\n')
    settings = SimpleNamespace(state_dir=tmp_path / "state", source=cfg,
                               collective={"cloud_peer": PEER})
    fake = Fake(notes={})
    beat(tmp_path, fake, settings=settings)                        # first look
    fake.notes["a.md"] = "a"
    fake.notes["b.md"] = "b"
    fake.note_text = {"a.md": "# a\n\n**For:** tower-b.\n",
                      "b.md": "# b\n\n**For:** laptop.\n"}
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10), settings=settings)
    text = "\n".join(fake.briefs)
    assert "a.md" in text and "b.md" not in text


def test_a_protected_repo_is_never_touched(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_ready, "PROTECTED", {"ProtectedLists"})
    fake = Fake(prs=[pr(7)], slug="rfd62794/ProtectedLists")
    b = beat(tmp_path, fake)
    assert fake.verified == [] and fake.merged == [] and "protected" in cw.render(b, why=True)


def test_the_cloud_is_off_after_two_beats_one_note_a_day_one_message_per_outage(tmp_path):
    """Name kept from before 2026-09-24; the behaviour changed. Robert mints no Tailscale
    keys, and the cloud's mail rides the git relay, so an outage is now one brief line per
    outage: no note on main, no message to Robert, no key ask."""
    fake = Fake(online=False)
    beat(tmp_path, fake)
    assert not any("off the tailnet" in b for b in fake.briefs)   # one miss is not an outage
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))
    offline = [b for b in fake.briefs if "off the tailnet" in b]
    assert len(offline) == 1 and "relay" in offline[0]
    beat(tmp_path, fake, now=NOW + timedelta(minutes=20))
    assert sum("off the tailnet" in b for b in fake.briefs) == 1
    fake.online = True
    beat(tmp_path, fake, now=NOW + timedelta(minutes=30))
    assert any("back on the tailnet" in b for b in fake.briefs)
    fake.online = False                                          # a new outage the same day
    beat(tmp_path, fake, now=NOW + timedelta(minutes=40))
    beat(tmp_path, fake, now=NOW + timedelta(minutes=50))
    assert sum("off the tailnet" in b for b in fake.briefs) == 2
    assert fake.put == [] and fake.told == []                    # no note, no key ask, ever
    assert not any("auth key" in b for b in fake.briefs)


def test_a_key_is_minted_once_per_outage_only_when_tailnet_mint_for_opts_in(tmp_path):
    minted = []
    fake = Fake(online=False)
    fake.mint = lambda install: minted.append(install) or f"minted for {install}"
    opted_cfg = tmp_path / "opted.toml"
    opted_cfg.write_text('[tailnet]\noauth_client = "x"\nmint_for = ["claude-cloud"]\n')
    opted = SimpleNamespace(state_dir=tmp_path / "state", source=opted_cfg,
                            collective={"cloud_peer": PEER})
    beat(tmp_path, fake, settings=opted)
    assert minted == []                                           # one miss is not an outage
    beat(tmp_path, fake, settings=opted, now=NOW + timedelta(minutes=10))
    beat(tmp_path, fake, settings=opted, now=NOW + timedelta(minutes=20))
    assert minted == ["claude-cloud"]
    assert any("minted for claude-cloud" in b for b in fake.briefs)
    plain_cfg = tmp_path / "plain.toml"
    plain_cfg.write_text('[tailnet]\noauth_client = "x"\n')
    plain = SimpleNamespace(state_dir=tmp_path / "s2", source=plain_cfg,
                            collective={"cloud_peer": PEER})
    beat(tmp_path, fake, settings=plain)
    beat(tmp_path, fake, settings=plain, now=NOW + timedelta(minutes=10))
    assert minted == ["claude-cloud"]                             # not opted in: no mint


def test_liveness_without_a_peer_or_tailscale_says_so_in_one_line(tmp_path):
    b = beat(tmp_path, Fake(), settings=st(tmp_path, peer=None))
    assert any("cloud_peer" in s.why for s in b.steps if s.lane == "liveness")
    b = beat(tmp_path / "t", Fake(tailscale=False), settings=st(tmp_path / "t"))
    assert any("tailscale is not available" in s.why for s in b.steps)


def test_a_missing_gh_is_one_clear_line(tmp_path):
    b = beat(tmp_path, Fake(gh_ok=False))
    assert "gh auth status" in cw.render(b, why=True)


def test_the_first_look_remembers_notes_then_new_laptop_notes_and_cloud_mail_are_surfaced(tmp_path):
    fake = Fake(notes={"old.md": "old"})
    beat(tmp_path, fake)
    assert fake.briefs == []                                   # nothing surfaced on first look
    fake.notes["2026-09-24-cloud-x.md"] = "cloud x"
    fake.notes["2026-09-24-tower-y.md"] = "tower y"
    fake.note_text = {"2026-09-24-cloud-x.md": "# x\n\n**For:** laptop Claude. **From:** claude-cloud.\n\n"
                                               "Can you run the Windows check on #7?\n",
                      "2026-09-24-tower-y.md": "# y\n\n**For:** claude-tower.\n"}
    fake.mail = [{"id": 3, "from": "claude-cloud", "to": "robert-claude-laptop", "text": "hello"},
                 {"id": 4, "from": "devin-laptop", "to": "robert-claude-laptop", "text": "not cloud"}]
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))
    text = "\n".join(fake.briefs)
    assert "cloud-x.md" in text and "tower-y" not in text
    assert "question in 2026-09-24-cloud-x.md: Can you run the Windows check on #7?" in text
    assert "cloud mail #3: hello" in text and "not cloud" not in text
    fake.briefs.clear()
    beat(tmp_path, fake, now=NOW + timedelta(minutes=20))
    assert fake.briefs == []                                   # the cursor moved; nothing twice


def test_a_question_about_a_verified_pr_is_answered_by_mail_else_on_the_pr(tmp_path):
    fake = Fake(prs=[pr(7, "claude/a", draft=True), pr(8, "claude/b", draft=True)],
                notes={})
    beat(tmp_path, fake)                                       # verifies #7 (one per beat)
    fake.mail = [{"id": 5, "from": "claude-cloud", "text": "is #7 green on Windows?"}]
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))      # verifies #8, answers #7 by mail
    assert any("#7 at 0000000 verified on the laptop" in t for _, t in fake.sent)
    fake.hub_up = False
    fake.notes["n.md"] = "n"
    fake.note_text = {"n.md": "# n\n\n**For:** laptop.\n\nstatus of #8?\n"}
    before = len(fake.commented)
    beat(tmp_path, fake, now=NOW + timedelta(minutes=20))      # hub down: the answer comments
    assert len(fake.commented) == before + 1 and "verified on the laptop" in fake.commented[-1][1]
    beat(tmp_path, fake, now=NOW + timedelta(minutes=30))
    assert len(fake.commented) == before + 1                   # answered once per question


def test_cloud_watch_does_not_re_answer_a_resurfaced_question(tmp_path):
    """The 645-duplicate bug: the hub renumbers a re-admitted message, so the same
    question resurfaces under a new source id (mail:100 -> mail:250). The answer's
    identity is (pr, sha), not (source, pr): one reply, however often it resurfaces."""
    fake = Fake(prs=[pr(7, draft=True)], notes={})
    beat(tmp_path, fake)                                       # verifies #7
    fake.mail = [{"id": 100, "from": "claude-cloud", "text": "is #7 green?"}]
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))
    assert len(fake.sent) == 1
    fake.mail = [{"id": 250, "from": "claude-cloud", "text": "is #7 green?"}]
    beat(tmp_path, fake, now=NOW + timedelta(minutes=20))      # re-admitted copy, new id
    assert len(fake.sent) == 1                                 # answered once


def test_answered_survives_a_new_instance(tmp_path):
    """A second Watch over the same state_dir rebuilds `answered` from cloud_watch.jsonl
    and does not re-answer."""
    fake = Fake(prs=[pr(7, draft=True)], notes={})
    beat(tmp_path, fake)
    fake.mail = [{"id": 100, "from": "claude-cloud", "text": "is #7 green?"}]
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))
    assert len(fake.sent) == 1
    fresh = cw.Beat(st(tmp_path), tmp_path, fake, dry_run=False, now=NOW)
    fresh.answer_lane([("mail:250", "is #7 green?")], [pr(7)])
    assert len(fake.sent) == 1


def test_cloud_watch_mail_is_signed_and_topic_tagged(tmp_path, monkeypatch):
    """The answer goes out signed and tagged `pr-<n>-verified` for read-time collapse:
    the injected seam sees the topic, and the default seam runs send_any - signature()
    signs the send and relay_send carries the topic."""
    from agentflow_loop import mailbox_relay
    fake = Fake(prs=[pr(146, draft=True)], notes={})
    beat(tmp_path, fake)                                       # verifies #146
    fake.mail = [{"id": 9, "from": "claude-cloud", "text": "is #146 green?"}]
    beat(tmp_path, fake, now=NOW + timedelta(minutes=10))
    assert fake.topics == ["pr-146-verified"]
    sent, sigs = {}, []
    monkeypatch.setattr(mailbox_client, "signature",
                        lambda *a, **k: sigs.append((a, k)) or {"at": "t"})
    monkeypatch.setattr(mailbox_relay, "open_relay", lambda block, repo=None, env=None: "B")
    monkeypatch.setattr(mailbox_relay, "relay_send",
                        lambda *a, **k: sent.update(kw=k) or 7)
    seams = cw.default_seams(SimpleNamespace(state_dir=tmp_path / "state"), tmp_path)
    seams.send_mail("claude-cloud", "#146 verified", topic="pr-146-verified")
    assert sigs and sent["kw"]["topic"] == "pr-146-verified"
    assert sent["kw"]["signed"] == {"at": "t"}


def test_dry_run_and_why_touch_nothing(tmp_path):
    fake = Fake(prs=[pr(7), pr(8, "claude/b")], online=False, notes={"a.md": "a"})
    settings = st(tmp_path)
    for why in (False, True):
        b = cw.beat(settings, tmp_path, seams=fake, dry_run=True, now=NOW)
        out = cw.render(b, why=why)
        assert "would run agentflow verify claude/x" in out
        assert ("waiting its turn" in out) is why               # skips only under --why
    assert fake.verified == fake.commented == fake.merged == fake.put == fake.told == []
    assert fake.sent == [] and fake.briefs == []
    assert not (tmp_path / "state").exists()


def test_a_second_beat_while_one_runs_is_a_no_op(tmp_path):
    settings = st(tmp_path)
    assert cw.take_lock(settings.state_dir, NOW.timestamp())
    assert cw.beat(settings, tmp_path, seams=Fake(prs=[pr(7)]), now=NOW) is None
    assert "another beat is running" in cw.render(None, why=False)
    cw.drop_lock(settings.state_dir)
    assert cw.beat(settings, tmp_path, seams=Fake(), now=NOW) is not None


def test_a_stale_lock_is_taken_over(tmp_path):
    settings = st(tmp_path)
    assert cw.take_lock(settings.state_dir, NOW.timestamp())
    later = (settings.state_dir / cw.LOCK).stat().st_mtime + cw.LOCK_STALE_S + 1
    assert cw.take_lock(settings.state_dir, later)


def test_the_cloud_level_spawns_a_detached_beat_and_is_opt_in(tmp_path):
    from agentflow_loop import config, levels
    spawned = []
    out = levels.cloud(None, {}, NOW, SimpleNamespace(spawn_cloud_watch=lambda: spawned.append(1)))
    assert out == {"spawned": True} and spawned == [1]
    assert "cloud" in levels.LEVELS and "cloud" not in config.Pulse().levels
    assert config.Pulse().cloud_minutes == (10, 10)


def test_the_beats_verifies_feed_the_smart_timers(tmp_path, monkeypatch):
    from agentflow_loop import pacing
    from agentflow_loop import verify as verify_mod
    got = {}
    monkeypatch.setattr(verify_mod, "verify",
                        lambda repo, branch, base="main", timing=None: got.update(timing=timing))
    seams = cw.default_seams(SimpleNamespace(state_dir=tmp_path / "state"), tmp_path)
    seams.verify("claude/x", "main")
    got["timing"]("start", NOW)
    assert pacing.open_starts(pacing.history(tmp_path / "state"))[0]["key"] == "claude/x"


def test_a_cloud_pr_flagged_for_the_other_platform_is_held_not_merged(tmp_path):
    fake = Fake(prs=[pr(7, body="Platform-safe: linux\n")])
    fake.platform = "win32"                     # the laptop's own verify is a Windows run
    reviewed(tmp_path)
    beat(tmp_path, fake)
    assert fake.verified and fake.merged == []
    assert any("needs a green Linux run" in b for b in fake.briefs)


def test_a_cloud_pr_flagged_for_this_platform_merges(tmp_path):
    fake = Fake(prs=[pr(7, body="Platform-safe: windows\n")])
    fake.platform = "win32"
    reviewed(tmp_path)
    beat(tmp_path, fake)
    assert [n for n, _ in fake.merged] == [7]
