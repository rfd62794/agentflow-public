"""shell_liveness: pid-file claim/reclaim and the heartbeat the doctor check reads."""

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

from agentflow_loop import shell_liveness as liv

DEAD = lambda *a: False        # noqa: E731 - pid_alive seam: nothing is alive
ALIVE = lambda *a: True        # noqa: E731 - pid_alive seam: everything is alive


def _pid_file(sd, pid, started=None):
    liv.pid_path(sd).parent.mkdir(parents=True, exist_ok=True)
    liv.pid_path(sd).write_text(json.dumps({"pid": pid, "started": started}),
                                encoding="utf-8")


def _heartbeat(sd, age_s):
    liv.write_heartbeat(sd, 999,
                        now=datetime.now(timezone.utc) - timedelta(seconds=age_s))


def test_claim_writes_pid_and_refuses_a_second_live_owner(tmp_path):
    sd = tmp_path / "state"
    assert liv.claim(sd, 111, pid_alive=ALIVE)
    owner = json.loads(liv.pid_path(sd).read_text(encoding="utf-8"))
    assert owner["pid"] == 111
    # A second claimant sees the live owner and is refused.
    assert not liv.claim(sd, 222, pid_alive=ALIVE)
    assert json.loads(liv.pid_path(sd).read_text())["pid"] == 111


def test_claim_is_idempotent_for_the_same_pid(tmp_path):
    sd = tmp_path / "state"
    assert liv.claim(sd, 111, pid_alive=ALIVE)
    assert liv.claim(sd, 111, pid_alive=ALIVE)   # already ours


def test_stale_pid_file_reclaimed(tmp_path):
    sd = tmp_path / "state"
    _pid_file(sd, 4242, started=time.time())
    # dead pid -> reclaim
    assert liv.claim(sd, 777, pid_alive=DEAD)
    assert json.loads(liv.pid_path(sd).read_text())["pid"] == 777


def test_reused_pid_is_reclaimed(tmp_path):
    """pid alive but recorded start doesn't match = a recycled pid, not the owner."""
    sd = tmp_path / "state"
    _pid_file(sd, 4242, started=time.time() - 3600)
    # the check sees the pid but rejects the start time -> dead to us
    check = lambda pid, started=None: started is None  # noqa: E731
    assert liv.claim(sd, 777, pid_alive=check)


def test_stale_heartbeat_is_reclaimed(tmp_path):
    """Live pid but heartbeat older than stale_after_s -> the supervisor is hung."""
    sd = tmp_path / "state"
    _pid_file(sd, 4242, started=None)
    _heartbeat(sd, liv.STALE_AFTER_S + 60)
    assert liv.claim(sd, 777, pid_alive=ALIVE)


def test_live_owner_with_fresh_heartbeat_is_not_reclaimed(tmp_path):
    sd = tmp_path / "state"
    _pid_file(sd, 4242, started=None)
    _heartbeat(sd, 5)
    assert not liv.claim(sd, 777, pid_alive=ALIVE)


def test_read_reports_pid_aliveness_and_heartbeat_age(tmp_path):
    sd = tmp_path / "state"
    lv = liv.read(sd, pid_alive=DEAD)
    assert (lv.pid, lv.alive, lv.heartbeat_age_s, lv.stale) == (None, False, None, False)
    _pid_file(sd, 4242)
    _heartbeat(sd, 10)
    lv = liv.read(sd, pid_alive=ALIVE)
    assert lv.pid == 4242 and lv.alive and 9 <= lv.heartbeat_age_s < 60 and not lv.stale
    lv = liv.read(sd, pid_alive=DEAD)
    assert lv.pid == 4242 and not lv.alive


def test_write_heartbeat_roundtrip_and_release(tmp_path):
    sd = tmp_path / "state"
    liv.claim(sd, os.getpid(), pid_alive=ALIVE)
    data = liv.write_heartbeat(sd, os.getpid(), tick=3)
    assert data["pid"] == os.getpid() and data["tick"] == 3
    assert liv.heartbeat_age_s(sd) < 60
    liv.release(sd)
    assert not liv.pid_path(sd).exists()


def test_a_stale_release_leaves_a_fresh_claim_intact(tmp_path):
    """A hung supervisor reclaimed by a new one must not unlink the new
    supervisor's pid file when it finally wakes and calls release()."""
    sd = tmp_path / "state"
    _pid_file(sd, 4242, started=time.time())    # the new supervisor's claim
    liv.release(sd)                             # the stale holder wakes, releases
    assert liv.pid_path(sd).exists()
    assert json.loads(liv.pid_path(sd).read_text())["pid"] == 4242


def test_release_treats_absent_or_unreadable_file_as_noop(tmp_path):
    sd = tmp_path / "state"
    liv.release(sd)                             # nothing ever claimed: no-op
    sd.mkdir(parents=True)
    liv.pid_path(sd).write_text("not json", encoding="utf-8")
    liv.release(sd)                             # unreadable: nobody's claim, left alone
    assert liv.pid_path(sd).read_text() == "not json"


def test_doctor_check_states(tmp_path):
    sd = tmp_path / "state"
    # never started: informational, not a failure
    out = liv.doctor_checks(sd, pid_alive=DEAD)
    assert out == [(True, "shell: not running (pulse task is the backstop)")]
    # alive + fresh heartbeat
    _pid_file(sd, 4242)
    _heartbeat(sd, 4)
    out = liv.doctor_checks(sd, pid_alive=ALIVE)
    assert out[0][0] and "alive" in out[0][1] and "pid 4242" in out[0][1]
    # stale heartbeat while a pid file exists: a finding
    _heartbeat(sd, liv.STALE_AFTER_S + 10)
    out = liv.doctor_checks(sd, pid_alive=ALIVE)
    assert not out[0][0] and "stale" in out[0][1]
    # dead pid (heartbeat itself is fresh - the supervisor just died)
    _heartbeat(sd, 4)
    out = liv.doctor_checks(sd, pid_alive=DEAD)
    assert not out[0][0] and "gone" in out[0][1]


@pytest.mark.windows_only(reason="the venv shim is a Windows shape")
def test_claim_accepts_the_venv_shim_that_launched_us(tmp_path, monkeypatch):
    sd = tmp_path / "state"
    monkeypatch.setattr(sys, "prefix", sys.base_prefix + "-venv")
    _pid_file(sd, os.getppid())                  # the launcher recorded the shim's pid
    assert liv.claim(sd, os.getpid(), pid_alive=ALIVE)
    assert json.loads(liv.pid_path(sd).read_text(encoding="utf-8"))["pid"] == os.getpid()


def test_claim_for_another_pid_does_not_take_our_parents_file(tmp_path):
    sd = tmp_path / "state"
    _pid_file(sd, os.getppid())
    assert not liv.claim(sd, os.getpid() + 100000, pid_alive=ALIVE)
    assert json.loads(liv.pid_path(sd).read_text(encoding="utf-8"))["pid"] == os.getppid()


def test_a_plain_childs_claim_does_not_take_its_live_parents_file(tmp_path, monkeypatch):
    """Outside the Windows venv shim a parent pid in the file is another owner."""
    sd = tmp_path / "state"
    monkeypatch.setattr(sys, "prefix", sys.base_prefix)          # not a venv
    _pid_file(sd, os.getppid())
    _heartbeat(sd, 5)
    assert not liv.claim(sd, os.getpid(), pid_alive=ALIVE)
    assert json.loads(liv.pid_path(sd).read_text(encoding="utf-8"))["pid"] == os.getppid()


@pytest.fixture
def shim(monkeypatch):
    """A Windows venv trampoline (faked on any OS): our own start time is 1000.0."""
    monkeypatch.setattr(liv, "_venv_shim", lambda: True)
    monkeypatch.setattr(liv, "_proc_started",
                        lambda pid: 1000.0 if pid == os.getpid() else None)


def test_claim_adopts_from_a_launcher_that_started_before_us(tmp_path, shim):
    sd = tmp_path / "state"
    _pid_file(sd, os.getppid(), started=999.5)
    assert liv.claim(sd, os.getpid(), pid_alive=ALIVE)
    assert json.loads(liv.pid_path(sd).read_text(encoding="utf-8"))["pid"] == os.getpid()


def test_claim_refuses_a_recycled_parent_pid_held_by_a_newer_process(tmp_path, shim):
    # The launcher died and its pid now belongs to a live supervisor that started after us.
    sd = tmp_path / "state"
    _pid_file(sd, os.getppid(), started=2000.0)
    assert not liv.claim(sd, os.getpid(), pid_alive=ALIVE)
    assert json.loads(liv.pid_path(sd).read_text(encoding="utf-8")) == {
        "pid": os.getppid(), "started": 2000.0}


def test_claim_under_the_shim_never_adopts_on_behalf_of_another_pid(tmp_path, shim):
    sd = tmp_path / "state"
    _pid_file(sd, os.getppid())
    assert not liv.claim(sd, os.getpid() + 100000, pid_alive=ALIVE)
    assert json.loads(liv.pid_path(sd).read_text(encoding="utf-8"))["pid"] == os.getppid()


def test_claim_off_the_shim_treats_its_parent_as_another_owner(tmp_path, monkeypatch):
    # Even a parent that started before us is only adopted under the venv trampoline;
    # otherwise the claim falls through to the ordinary live-owner check.
    sd = tmp_path / "state"
    monkeypatch.setattr(liv, "_venv_shim", lambda: False)
    monkeypatch.setattr(liv, "_proc_started", lambda pid: 1000.0)
    _pid_file(sd, os.getppid(), started=999.5)
    assert not liv.claim(sd, os.getpid(), pid_alive=ALIVE)
    assert json.loads(liv.pid_path(sd).read_text(encoding="utf-8"))["pid"] == os.getppid()
    assert liv.claim(sd, os.getpid(), pid_alive=DEAD)         # a dead parent is reclaimed
    assert json.loads(liv.pid_path(sd).read_text(encoding="utf-8"))["pid"] == os.getpid()


def test_a_pid_file_replaced_while_it_is_being_reclaimed_is_not_unlinked(tmp_path):
    sd = tmp_path / "state"
    _pid_file(sd, 111, started=1.0)

    def check(pid, started=None):
        if pid == 111:                           # the owner looks dead; another claimant wins the reclaim
            _pid_file(sd, 222, started=2.0)
            return False
        return True

    assert not liv.claim(sd, 777, pid_alive=check)
    assert json.loads(liv.pid_path(sd).read_text(encoding="utf-8"))["pid"] == 222
