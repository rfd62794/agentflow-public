"""`agentflow free inventory|status` (free_cli): printing the stored provider
snapshot, re-fetching it on --refresh, and the daily status text.

The seams are the agentflow_free functions the CLI calls lazily: a stored
snapshot is a real inventory.json the test writes under tmp_path, and
inventory.refresh / status.text are faked so no provider HTTP call runs and
the arguments free_cli hands them can be asserted on.
"""

import json
from types import SimpleNamespace

from agentflow_loop import free_cli
from agentflow_loop import doctor
from agentflow_loop import free_ramp
from agentflow_free import bench, inventory, status


def _settings(tmp_path, **kw):
    kw.setdefault("state_dir", tmp_path / "state")
    return SimpleNamespace(**kw)


def _write_inventory(settings, doc):
    folder = settings.state_dir / "free"
    folder.mkdir(parents=True)
    (folder / "inventory.json").write_text(json.dumps(doc), encoding="utf-8")


# --- free inventory -----------------------------------------------------------------

def test_inventory_without_a_snapshot_points_at_refresh(tmp_path, capsys):
    settings = _settings(tmp_path, free={})
    # No `refresh` attribute on args - main falls back to False via getattr.
    rc = free_cli.main(settings, SimpleNamespace(free_cmd="inventory"))
    assert rc == 1
    out = capsys.readouterr().out
    assert "no inventory yet" in out and "--refresh" in out


def test_inventory_refresh_without_providers_is_refused(tmp_path, capsys, monkeypatch):
    calls = []
    monkeypatch.setattr(inventory, "refresh", lambda *a, **k: calls.append((a, k)))
    args = SimpleNamespace(free_cmd="inventory", refresh=True)
    # A settings with no [free] table at all, and one whose providers list is
    # empty, hit the same refusal before any fetch is attempted.
    for settings in (_settings(tmp_path), _settings(tmp_path, free={"providers": []})):
        rc = free_cli.main(settings, args)
        assert rc == 2
        assert "no providers configured" in capsys.readouterr().out
    assert calls == []


def test_inventory_refresh_fetches_then_prints_the_new_doc(tmp_path, capsys, monkeypatch):
    seen = {}
    doc = {"fetched_at": "2026-10-01T09:00:00",
           "providers": {"openrouter": {"models": [{"id": "m1", "free": True}],
                                        "limits": {}, "picks": {}}}}

    def refresh(lane, state_dir, *, settings=None, read_secret=None):
        seen.update(lane=lane, state_dir=state_dir, settings=settings,
                    read_secret=read_secret)
        return doc

    monkeypatch.setattr(inventory, "refresh", refresh)
    settings = _settings(tmp_path, free={"providers": ["openrouter"]})
    rc = free_cli.main(settings, SimpleNamespace(free_cmd="inventory", refresh=True))
    assert rc == 0
    assert seen["lane"] == settings.free
    assert seen["state_dir"] == settings.state_dir
    assert seen["settings"] is settings
    assert seen["read_secret"] is doctor.read_secret
    out = capsys.readouterr().out
    assert f"refreshed -> {settings.state_dir / 'free' / 'inventory.json'}" in out
    assert "openrouter: 1 chat models, 1 free" in out


def test_inventory_prints_providers_sorted_with_limits_picks_and_errors(tmp_path, capsys):
    settings = _settings(tmp_path, free={})
    _write_inventory(settings, {
        "fetched_at": "2026-10-01T09:00:00",
        "errors": ["groq: HTTP 429"],
        "providers": {
            # Names are out of order on purpose: the listing sorts them.
            "zeta": {"models": [],
                     "limits": {"requests_per_day": 100},
                     "picks": {}},
            "alpha": {"models": [{"id": "m1", "free": True},
                                 {"id": "m2", "free": False},
                                 {"id": "m3", "free": True}],
                      "limits": {"requests_per_day": 50, "remaining": 12,
                                 "source": "GET /api/v1/key"},
                      # A falsy pick slug is skipped, not printed.
                      "picks": {"review": "m1", "summarize": None}},
        }})
    rc = free_cli.main(settings, SimpleNamespace(free_cmd="inventory", refresh=False))
    assert rc == 0
    out = capsys.readouterr().out
    assert "  ! groq: HTTP 429" in out
    alpha = "alpha: 3 chat models, 2 free; daily cap 50 (12 left) [GET /api/v1/key]"
    # No `remaining` and no `source`: the line carries the cap only, with the
    # code's "learned" default for where the number came from.
    zeta = "zeta: 0 chat models, 0 free; daily cap 100 [learned]"
    assert alpha in out and zeta in out
    assert out.index(alpha) < out.index(zeta)
    assert "review" in out and "-> m1" in out
    assert "summarize" not in out
    assert "fetched_at 2026-10-01T09:00:00" in out


# --- free status ---------------------------------------------------------------------

def test_status_prints_the_lane_text_and_returns_zero(tmp_path, capsys, monkeypatch):
    seen = {}

    def text(settings):
        seen["settings"] = settings
        return "STATUS-TEXT"

    monkeypatch.setattr(status, "text", text)
    settings = _settings(tmp_path, free={})
    rc = free_cli.main(settings, SimpleNamespace(free_cmd="status"))
    assert rc == 0
    assert seen["settings"] is settings
    # `free status` appends free_ramp.status_trailer: one `ramp:` line per
    # workload, all "advisory" while no ramp.json exists under state_dir.
    trailer = "".join(f"ramp: {name} advisory\n" for name in free_ramp.WORKLOADS)
    assert capsys.readouterr().out == "STATUS-TEXT\n" + trailer


# --- dispatch -------------------------------------------------------------------------

def test_bench_delegates_to_agentflow_free_with_the_secret_reader(tmp_path, monkeypatch):
    seen = {}

    def main(settings, args, *, read_secret=None):
        seen.update(settings=settings, args=args, read_secret=read_secret)
        return 0

    monkeypatch.setattr(bench, "main", main)
    settings = _settings(tmp_path, free={})
    args = SimpleNamespace(free_cmd="bench", models="openrouter:foo:free",
                           task="review_task", rubric=None, max_usd=0.25)
    assert free_cli.main(settings, args) == 0
    assert seen["settings"] is settings and seen["args"] is args
    assert seen["read_secret"] is doctor.read_secret


def test_an_unknown_subcommand_is_a_usage_error(tmp_path):
    settings = _settings(tmp_path, free={})
    assert free_cli.main(settings, SimpleNamespace(free_cmd="bogus")) == 2
