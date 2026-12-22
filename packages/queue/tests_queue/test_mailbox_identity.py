"""mailbox_identity: the actor a mailbox process settles on when the environment
carries no name (a scheduled task has no AGENTFLOW_AGENT / DQ_ACTOR), and the
`mailbox identity:` doctor row built on it. Hermetic: tmp_path, injected env
dicts, a fake hub transport, fake keys - no real hub, token or key.
"""

import os

from directive_queue_mcp import mailbox_client as mc
from directive_queue_mcp import mailbox_identity as mi


def toml(tmp_path, body):
    p = tmp_path / "agentflow.toml"
    p.write_text(body, encoding="utf-8")
    return {"AGENTFLOW_CONFIG": str(p)}


def token_file(tmp_path, value="s3cret"):
    p = tmp_path / "mailbox.token"
    p.write_text(value, encoding="utf-8")
    os.chmod(p, 0o600)
    return p


class Hub:
    """A fake transport: named hubs that answer and a seeded inbox."""

    def __init__(self, up=("http://b:8789",), inbox=()):
        self.up, self.inbox, self.calls = set(up), list(inbox), []

    def __call__(self, hub, tok, method, path, body, timeout):
        self.calls.append((hub, method, path, body, tok))
        if hub not in self.up:
            raise mc.MailboxError(f"hub unreachable at {hub}: timed out")
        if method == "POST":
            return {"id": 41}
        params = dict(p.split("=", 1) for p in path.split("?", 1)[-1].split("&"))
        since = int(params.get("since") or 0)
        key = params.get("key")
        if key is None:
            return {"messages": [m for m in self.inbox if m["id"] > since]}
        return {"messages": [m for m in self.inbox
                             if (m["mid"] > key if m.get("mid") else m["id"] > since)]}


def _signing(tmp_path, name, repo, actors=()):
    """An install with both key pairs published into `repo` plus its
    docs/identity/<name>.actors file - the same helper shape test_mailbox_client uses."""
    from directive_queue_mcp import identity
    state = tmp_path / f"{name}-state"
    identity.publish(identity.init(state, name), repo)
    (repo / "docs" / "identity" / f"{name}.actors").write_text(
        "\n".join([name, *actors]) + "\n", encoding="utf-8")
    cfg = tmp_path / f"{name}.toml"
    cfg.write_text(f'[install]\nname = "{name}"\nstate_dir = "{state.as_posix()}"\n')
    return {"AGENTFLOW_CONFIG": str(cfg)}


# ---- resolve_actor's order -----------------------------------------------------------------

def test_env_agent_wins():
    env = {"AGENTFLOW_AGENT": "devin-ide", "DQ_ACTOR": "devin-overseer"}
    block = {"headless_identity": True}
    assert mi.resolve_actor(env, "tower-b", block) == ("devin-ide", "env")


def test_dq_actor_second():
    env = {"DQ_ACTOR": "devin-overseer"}
    block = {"headless_identity": True}
    assert mi.resolve_actor(env, "tower-b", block) == ("devin-overseer", "dq_actor")


def test_flag_off_leaves_no_identity_problem(tmp_path):
    """Flag absent and flag explicitly false both keep today's behaviour: the
    scheduled-task env still names its missing pieces instead of silently
    borrowing a made-up identity."""
    tok = token_file(tmp_path)
    for flag in ("", "headless_identity = false\n"):
        env = toml(tmp_path, '[install]\nname = "tower-b"\n'
                             '[mailbox]\nhub_url = "http://b:8789"\n'
                             f'token_file = "{tok.as_posix()}"\n' + flag)
        s = mc.settings(env)
        assert s.agent == ""
        assert "no identity: set AGENTFLOW_AGENT or DQ_ACTOR" in s.problems


def test_flag_on_uses_install_scoped_actor():
    """`headless_identity = true` derives the install-scoped overseer actor:
    human_actor(headless_actor) - the same name shape tower-b.actors already
    declares as devin-overseer-tower (commit 28669ddc5). Never a robert-claude-*
    human identity, always lowercase, and the bare base when the install has no
    INSTALL_SUFFIXES row."""
    block = {"headless_identity": True}
    assert mi.resolve_actor({}, "personal-laptop", block) == \
        ("devin-overseer-laptop", "install")
    assert mi.resolve_actor({}, "tower-b", block) == ("devin-overseer-tower", "install")
    assert mi.resolve_actor({}, "", block) == ("devin-overseer", "install")
    for install in ("tower-b", "personal-laptop", "towera", ""):
        actor, _ = mi.resolve_actor({}, install, block)
        assert actor == actor.lower() and not actor.startswith("robert-claude")
    # a custom [mailbox] headless_actor scopes through the same suffix rule
    assert mi.resolve_actor({}, "tower-b",
                            {"headless_identity": True, "headless_actor": "claude-app"}) == \
        ("claude-app-tower", "install")


def test_unknown_and_empty_count_as_unset():
    block = {"headless_identity": True}
    assert mi.resolve_actor({"AGENTFLOW_AGENT": "unknown", "DQ_ACTOR": ""},
                            "tower-b", block) == ("devin-overseer-tower", "install")
    assert mi.resolve_actor({"AGENTFLOW_AGENT": "unknown", "DQ_ACTOR": "unknown"},
                            "tower-b", {}) == ("", "none")
    assert mi.resolve_actor({"AGENTFLOW_AGENT": ""}, "tower-b", {}) == ("", "none")
    assert mi.resolve_actor(None, "tower-b", None) == ("", "none")   # never raises
    assert mi.resolve_actor({"AGENTFLOW_AGENT": "  "}, 42, []) == ("", "none")


def test_scheduled_task_env_reads_mail(tmp_path, monkeypatch):
    """A scheduled task's whole world - AGENTFLOW_CONFIG, AGENTFLOW_MAILBOX_HUB
    and a token file, no identity env at all - reads its mail once
    headless_identity is on."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    tok = token_file(tmp_path)
    env = toml(tmp_path, '[install]\nname = "tower-b"\n'
                         '[mailbox]\nheadless_identity = true\n')
    env.update(AGENTFLOW_MAILBOX_HUB="http://b:8789",
               AGENTFLOW_MAILBOX_TOKEN_FILE=str(tok))
    s = mc.settings(env)
    assert s.problems == () and s.agent == "devin-overseer-tower"
    hub = Hub(inbox=[{"id": 1, "at": "t", "from": "tobor",
                      "to": "devin-overseer-tower", "text": "beat wake"}])
    assert [m["text"] for m in mc.read_new(s, transport=hub)] == ["beat wake"]


def test_overseer_actor_verdict_reasons(tmp_path):
    """The section-1-point-3 diagnosis, hermetically: one fake repo, one signer
    per real install whose docs/identity/<install>.actors differs on the
    overseer names (the declared sets below mirror the tracked files as this
    diagnosis found them), and a message `from` each overseer actor signed by
    each install. Result: every failure is "actor ... not declared by ..." -
    suspect 1, the `from` name missing from the signer's .actors file; the
    signature itself verifies everywhere and no key is stale. The unscoped
    `devin-overseer` - DQ_ACTOR on every install, and the driver's mail_name()
    on installs with no INSTALL_SUFFIXES row (towera) - was undeclared on
    towera and cleanroom, which is the BAD SIGNATURE row doctor groups."""
    from directive_queue_mcp import identity
    repo = tmp_path / "ids"
    declared = {
        "tower-b": ["devin-tower-overseer", "devin-overseer", "devin-overseer-tower"],
        "personal-laptop": ["devin-laptop-overseer", "devin-overseer"],
        "towera": ["devin-overseer-towera", "devin-towera-overseer"],
        "cleanroom": ["devin-overseer-cleanroom", "devin-cleanroom-overseer"],
    }
    envs = {name: _signing(tmp_path, name, repo, actors=actors)
            for name, actors in declared.items()}
    known = identity.signers(repo)
    senders = ("devin-overseer", "devin-tower-overseer", "devin-laptop-overseer")
    reasons = {}
    for signer in declared:
        for sender in senders:
            msg = {"from": sender, "to": "all", "text": "beat",
                   **mc.signature(sender, "all", "beat", env=envs[signer])}
            reasons[(signer, sender)] = identity.verdict_reason(msg, known, repo)

    # An install's own overseer names verify under its own key.
    assert reasons[("tower-b", "devin-overseer")] == "ok"
    assert reasons[("tower-b", "devin-tower-overseer")] == "ok"
    assert reasons[("personal-laptop", "devin-overseer")] == "ok"
    assert reasons[("personal-laptop", "devin-laptop-overseer")] == "ok"
    # A foreign install's scoped name correctly fails - one install's key can
    # never vouch for another install's overseer.
    assert reasons[("tower-b", "devin-laptop-overseer")] == \
        ("actor 'devin-laptop-overseer' not declared by 'tower-b' "
         "(docs/identity/tower-b.actors)")
    assert reasons[("personal-laptop", "devin-tower-overseer")] == \
        ("actor 'devin-tower-overseer' not declared by 'personal-laptop' "
         "(docs/identity/personal-laptop.actors)")
    # The diagnosed failure: the shared unscoped literal was missing on
    # towera and cleanroom while tower-b and personal-laptop declared it.
    assert reasons[("towera", "devin-overseer")] == \
        ("actor 'devin-overseer' not declared by 'towera' "
         "(docs/identity/towera.actors)")
    assert reasons[("cleanroom", "devin-overseer")] == \
        ("actor 'devin-overseer' not declared by 'cleanroom' "
         "(docs/identity/cleanroom.actors)")
    assert reasons[("towera", "devin-tower-overseer")].startswith(
        "actor 'devin-tower-overseer' not declared")
    assert reasons[("cleanroom", "devin-laptop-overseer")].startswith(
        "actor 'devin-laptop-overseer' not declared")

    # The fix is one line per .actors file - never a key change: declare the
    # shared overseer literal where it was missing and the same mail verifies.
    for install in ("towera", "cleanroom"):
        path = repo / "docs" / "identity" / f"{install}.actors"
        path.write_text(path.read_text(encoding="utf-8") + "devin-overseer\n",
                        encoding="utf-8")
        msg = {"from": "devin-overseer", "to": "all", "text": "beat",
               **mc.signature("devin-overseer", "all", "beat", env=envs[install])}
        assert identity.verdict_reason(msg, known, repo) == "ok"


def test_doctor_identity_row_names_actor_and_source():
    assert mi.doctor_line({"AGENTFLOW_AGENT": "devin-ide"}, "tower-b", {}) == \
        [(True, "mailbox identity: devin-ide via env")]
    assert mi.doctor_line({"DQ_ACTOR": "devin-overseer"}, "tower-b", {}) == \
        [(True, "mailbox identity: devin-overseer via dq_actor")]
    assert mi.doctor_line({}, "personal-laptop", {"headless_identity": True}) == \
        [(True, "mailbox identity: devin-overseer-laptop via install")]
    # Flag off and nothing in the env: the dry run names what the flag would use.
    assert mi.doctor_line({}, "tower-b", {}) == \
        [(True, "mailbox identity: none via none (flag off, would be "
                "devin-overseer-tower)")]
    failed = [{"from": "devin-overseer",
               "verify_reason": "actor 'devin-overseer' not declared by 'towera' "
                                "(docs/identity/towera.actors)"}]
    rows = mi.doctor_line({}, "towera", {}, failed=failed)
    assert rows[1] == (False, "overseer mail: actor 'devin-overseer' not declared "
                              "by 'towera' (docs/identity/towera.actors), fix: "
                              "add the actor to docs/identity/<signer>.actors and commit")
