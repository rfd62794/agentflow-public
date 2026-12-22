"""agentflow tailnet mint|join: real sealing, the Tailscale API and `tailscale up` faked."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import tailnet
from directive_queue_mcp import identity

NOW = datetime(2026, 9, 24, 18, 0, tzinfo=timezone.utc)
SECRET = "tskey-client-kABC-notarealsecret"
KEY = "tskey-auth-kXYZ-notarealkey"


class Api:
    def __init__(self, key=KEY):
        self.calls, self.key = [], key

    def __call__(self, url, *, form=None, body=None, bearer=""):
        self.calls.append((url.rsplit("/v2/", 1)[-1], form, body, bearer))
        if url.endswith("/oauth/token"):
            return {"access_token": "tok-1", "token_type": "Bearer"}
        return {"id": "k1", "key": self.key}


def install(tmp_path, name, toml=""):
    state = tmp_path / name
    identity.init(state, name)
    cfg = tmp_path / f"{name}.toml"
    cfg.write_text(toml, encoding="utf-8")
    return SimpleNamespace(name=name, state_dir=state, source=cfg)


@pytest.fixture
def pair(tmp_path):
    """A laptop holding the sealed OAuth client, a cloud with its key published in the repo."""
    repo = tmp_path / "repo"
    laptop = install(tmp_path, "personal-laptop")
    cloud = install(tmp_path, "claude-cloud")
    identity.publish(identity.paths(cloud.state_dir, cloud.name), repo)
    identity.publish(identity.paths(laptop.state_dir, laptop.name), repo)
    known = identity.directory(repo)
    env = identity.seal(json.dumps({"client_id": "kABC", "client_secret": SECRET}).encode(),
                        known["personal-laptop"], to="personal-laptop", sender="robert")
    note = tmp_path / "tailnet-oauth.enc.md"
    note.write_text(identity.note_text(env), encoding="utf-8")
    laptop.source.write_text(f'[tailnet]\noauth_client = "{note.as_posix()}"\n'
                             'mint_for = ["claude-cloud"]\n', encoding="utf-8")
    cloud.source.write_text('[tailnet]\nsocket = "/tmp/ts.sock"\n', encoding="utf-8")
    return SimpleNamespace(repo=repo, laptop=laptop, cloud=cloud)


def test_mint_asks_for_one_single_use_ephemeral_preauthorized_tagged_key():
    api = Api()
    key = tailnet.mint_key({"client_id": "kABC", "client_secret": SECRET},
                           install="claude-cloud", post=api)
    assert key == KEY
    (token_path, form, _, _), (keys_path, _, body, bearer) = api.calls
    assert token_path == "oauth/token" and form["client_secret"] == SECRET
    assert keys_path == "tailnet/-/keys" and bearer == "tok-1"
    create = body["capabilities"]["devices"]["create"]
    assert create == {"reusable": False, "ephemeral": True, "preauthorized": True,
                      "tags": ["tag:cloud"]}
    assert body["expirySeconds"] == 3600
    with pytest.raises(tailnet.TailnetError, match="tskey-auth-"):
        tailnet.mint_key({"client_id": "k", "client_secret": SECRET}, install="x",
                         post=Api(key="not-a-key"))


def test_mint_then_join_round_trip_never_shows_a_secret(pair):
    mailed = []
    line = tailnet.mint_for(pair.laptop, "claude-cloud", repo=pair.repo, post=Api(),
                            send=lambda to, text: mailed.append((to, text)) or "mailed #7")
    assert line == "mailed #7" and mailed[0][0] == "claude-cloud"
    text = mailed[0][1]
    assert text.startswith(tailnet.PREFIX) and KEY not in text and SECRET not in text
    seen = {}

    def run(cmd):
        key_file = Path(cmd[cmd.index("up") + 1].split("file:", 1)[1])
        seen["key"], seen["file"], seen["cmd"] = key_file.read_text(), key_file, cmd
        return 0, "Success."

    msgs = [{"id": 3, "text": "unrelated"}, {"id": 7, "from": "robert-claude-laptop",
                                              "to": "claude-cloud", "text": text}]
    out = tailnet.join(pair.cloud, msgs, run=run)
    assert "joined the tailnet as claude-cloud" in out and KEY not in out
    assert seen["key"] == KEY and not seen["file"].exists()           # deleted at once
    assert seen["cmd"][:2] == ["tailscale", "--socket=/tmp/ts.sock"]
    assert "--advertise-tags=tag:cloud" in seen["cmd"] and KEY not in " ".join(seen["cmd"])
    with pytest.raises(tailnet.TailnetError, match="no unexpired"):
        tailnet.join(pair.cloud, msgs, run=run)                       # single-use: never twice


def test_join_skips_expired_keys_and_keys_for_another_install(pair):
    mailed = []
    tailnet.mint_for(pair.laptop, "claude-cloud", repo=pair.repo, post=Api(),
                     send=lambda to, text: mailed.append(text))
    msgs = [{"id": 1, "text": mailed[0]}]
    with pytest.raises(tailnet.TailnetError, match="no unexpired"):
        tailnet.join(pair.cloud, msgs, run=lambda cmd: (0, ""),
                     now=datetime.now(timezone.utc) + timedelta(hours=2))
    with pytest.raises(tailnet.TailnetError, match="no unexpired"):
        tailnet.join(pair.laptop, msgs, run=lambda cmd: (0, ""))      # sealed to the cloud


def test_a_failed_up_says_so_and_the_key_is_still_spent(pair):
    mailed = []
    tailnet.mint_for(pair.laptop, "claude-cloud", repo=pair.repo, post=Api(),
                     send=lambda to, text: mailed.append(text))
    with pytest.raises(tailnet.TailnetError, match="tailscale up failed"):
        tailnet.join(pair.cloud, [{"id": 1, "text": mailed[0]}],
                     run=lambda cmd: (1, "backend error: invalid key"))
    with pytest.raises(tailnet.TailnetError, match="no unexpired"):
        tailnet.join(pair.cloud, [{"id": 1, "text": mailed[0]}], run=lambda cmd: (0, ""))


def test_without_the_one_time_oauth_client_mint_names_the_missing_step(tmp_path, pair):
    bare = install(tmp_path, "tower-b")
    with pytest.raises(tailnet.TailnetError, match="oauth_client"):
        tailnet.mint_for(bare, "claude-cloud", repo=pair.repo, post=Api(),
                         send=lambda to, text: "x")
    with pytest.raises(tailnet.TailnetError, match="no public key for nobody"):
        tailnet.mint_for(pair.laptop, "nobody", repo=pair.repo, post=Api(),
                         send=lambda to, text: "x")

