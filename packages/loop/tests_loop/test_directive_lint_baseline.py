"""Lint_New_Warnings_Only: the committed shrink-only lint baseline. Fakes
throughout - tmp_path baseline files and hand-built LintResult/Finding lists,
no real repo, no real lint of the workspace."""
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentflow_loop import directive_lint as dl
from agentflow_loop import directive_lint_baseline as lb

ROOT = Path("DemoRepo")
D = ROOT / "docs" / "directives" / "X_Directive.md"


def finding(code="model-row", msg="no Model row", level="warning",
            path=D, line=None):
    return dl.Finding(Path(path), line, code, msg, level)


def result(*fs, path=D):
    return dl.LintResult(Path(path), list(fs))


def write_baseline(root: Path, warnings=(), allowlist=()):
    doc = {"version": 1, "generated": "2026-10-05T00:00:00+00:00",
           "warnings": sorted(warnings), "error_allowlist": list(allowlist)}
    p = root / "docs" / "lint-baseline.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return p


def clean_git(*a, **k):
    return (0, "")


# --- the fingerprint ----------------------------------------------------------


def test_fingerprint_uses_file_name_not_path():
    a = finding(path="C:/ws/worktree/docs/directives/X.md")
    b = finding(path="C:/ws/live/docs/directives/X.md")
    assert lb.fingerprint(a.path, a.code, a.message) == \
        lb.fingerprint(b.path, b.code, b.message)


def test_fingerprint_normalizes_drift():
    m1 = "`x` has no `def x` in C:\\GitHub\\AgentFlow\\packages/loop/a.py:42"
    m2 = "`x` has no `def x` in packages/loop/a.py:97"
    assert lb.normalize(m1) == lb.normalize(m2)
    assert "packages/loop/a.py" in lb.normalize(m1)


def test_normalize_strips_shas_counts_and_whitespace():
    m1 = "branch is 599 lines behind 5d7216689abc;  saw   it"
    m2 = "branch is <N> lines behind <sha>; saw it"
    assert lb.normalize(m1) == lb.normalize(m2)


def test_identical_messages_different_lines_share_fingerprint():
    f1 = finding(msg="same warning", path=D, line=10)
    f2 = finding(msg="same warning", path=D, line=80)
    assert lb.fingerprint(f1.path, f1.code, f1.message) == \
        lb.fingerprint(f2.path, f2.code, f2.message)


# --- load / partition ----------------------------------------------------------


def test_absent_baseline_means_no_baseline(tmp_path):
    assert lb.load(tmp_path) is None
    parts = lb.partition([result(finding())],
                         load_fn=lambda root: lb.load(root))
    # no file anywhere -> not "seen"; everything surfaces as new
    assert parts.baseline_seen is False
    assert len(parts.new) == 1


def test_corrupt_baseline_fails_loud(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "lint-baseline.json").write_text("{not json")
    with pytest.raises(lb.BaselineError):
        lb.load(tmp_path)


def test_partition_splits_new_baselined_fixed(tmp_path):
    old = finding(code="old-rule", msg="old warning")
    new = finding(code="new-rule", msg="new warning")
    write_baseline(tmp_path, [lb.fingerprint(old.path, old.code, old.message),
                              "gone.md|dead-rule|not produced anymore"])
    roots = {D.parents[1].parent: tmp_path}  # 'DemoRepo/docs/directives' -> tmp_path? use real root
    # paths under tmp_path so repo_root_of finds the file
    p_old = tmp_path / "docs" / "directives" / "old.md"
    p_new = tmp_path / "docs" / "directives" / "new.md"
    old = finding(code="old-rule", msg="old warning", path=p_old)
    new = finding(code="new-rule", msg="new warning", path=p_new)
    write_baseline(tmp_path, [lb.fingerprint(p_old, "old-rule", "old warning"),
                              "gone.md|dead-rule|not produced anymore"])
    parts = lb.partition([result(old, path=p_old), result(new, path=p_new)])
    assert parts.baseline_seen is True
    assert [f.code for f in parts.new] == ["new-rule"]
    assert parts.baselined == 1
    assert parts.fixed == 1


def test_errors_are_new_unless_allowlisted_with_reason(tmp_path):
    p = tmp_path / "docs" / "directives" / "x.md"
    err = finding(code="queue-status", msg="bad status", level="error", path=p)
    warn = finding(path=p)
    fp = lb.fingerprint(p, "queue-status", "bad status")
    write_baseline(tmp_path, [lb.fingerprint(p, warn.code, warn.message)],
                   [{"fingerprint": fp, "reason": "pre-existing, tracked elsewhere"}])
    parts = lb.partition([result(err, warn, path=p)])
    assert [f.code for f in parts.new] == []
    assert parts.allowlisted == 1
    assert parts.baselined == 1


def test_errors_never_baselined_without_reason(tmp_path):
    p = tmp_path / "docs" / "directives" / "x.md"
    err = finding(code="queue-status", msg="bad status", level="error", path=p)
    fp = lb.fingerprint(p, "queue-status", "bad status")
    write_baseline(tmp_path, [], [{"fingerprint": fp, "reason": "  "}])
    parts = lb.partition([result(err, path=p)])
    codes = [f.code for f in parts.new]
    assert "lint-baseline" in codes and "queue-status" in codes
    assert parts.allowlisted == 0


def test_unreadable_baseline_reports_everything_new(tmp_path):
    p = tmp_path / "docs" / "directives" / "x.md"
    write_baseline(tmp_path, [])
    (tmp_path / "docs" / "lint-baseline.json").write_text("{corrupt")
    parts = lb.partition([result(finding(path=p), path=p)])
    codes = [f.code for f in parts.new]
    assert "lint-baseline" in codes and "model-row" in codes


# --- summary shape ----------------------------------------------------------


def test_summary_shapes(tmp_path):
    p = tmp_path / "docs" / "directives" / "x.md"
    base = finding(code="old", msg="old", path=p)
    new_err = finding(code="bad", msg="bad", level="error", path=p)
    new_warn = finding(code="warn", msg="warn", path=p)
    write_baseline(tmp_path, [lb.fingerprint(p, "old", "old")])
    results = [result(base, new_err, new_warn, path=p)]
    line = dl.summary(results)
    assert line == (f"lint: new: 1 errors, 1 warnings; baseline: 1 (0 fixed) "
                    f"across {len(results)} directive(s)")
    assert dl.summary([result(base, path=p)]) == "lint: clean (baseline: 1)"
    # no baseline anywhere (a different root with no file) -> old shape stands
    other = tmp_path / "nobase" / "docs" / "directives" / "x.md"
    assert dl.summary([result(finding(path=other), path=other)]) == \
        "lint: 0 error(s), 1 warning(s) across 1 directive(s) (worst: x.md)"


def test_fixed_entries_reported(tmp_path):
    p = tmp_path / "docs" / "directives" / "x.md"
    live = finding(code="live", msg="still fires", path=p)
    write_baseline(tmp_path, [lb.fingerprint(p, "live", "still fires"),
                              "gone.md|dead-rule|not produced anymore"])
    parts = lb.partition([result(live, path=p)])
    assert parts.fixed == 1
    assert [f.code for f in parts.new] == []
    assert dl.summary([result(live, path=p)]) == \
        "lint: clean (baseline: 2, 1 fixed)"


# --- update: shrink-only ratchet ------------------------------------------------


def test_update_refuses_dirty_file(tmp_path):
    write_baseline(tmp_path, [])
    rep = lb.update(tmp_path, [], allow_add=True,
                    git=lambda *a: (0, " M docs/lint-baseline.json"))
    assert rep.error and "dirty" in rep.error


def test_update_baseline_shrinks_only(tmp_path):
    p = tmp_path / "docs" / "directives" / "x.md"
    old_fp = "old.md|old|old"
    keep = finding(code="keep", msg="keep me", path=p)
    write_baseline(tmp_path, [old_fp, lb.fingerprint(p, "keep", "keep me")])
    results = [result(keep, finding(code="fresh", msg="fresh", path=p), path=p)]
    rep = lb.update(tmp_path, results, allow_add=False, git=clean_git)
    assert rep.error and "--allow-add" in rep.error
    rep = lb.update(tmp_path, results, allow_add=True, git=clean_git)
    assert rep.written and rep.added == 1 and rep.removed == 1
    doc = json.loads((tmp_path / "docs" / "lint-baseline.json").read_text())
    assert "keep me" in "\n".join(doc["warnings"])
    assert "fresh" in "\n".join(doc["warnings"])
    assert old_fp not in doc["warnings"]


def test_first_generation_is_the_allowed_add(tmp_path):
    p = tmp_path / "docs" / "directives" / "x.md"
    results = [result(finding(code="a", msg="one", path=p), path=p)]
    rep = lb.update(tmp_path, results, allow_add=False, git=clean_git)
    assert rep.written and rep.first_gen and rep.added == 1


def test_update_never_baselines_errors(tmp_path):
    p = tmp_path / "docs" / "directives" / "x.md"
    err = finding(level="error", code="queue-status", msg="bad", path=p)
    warn = finding(code="ok", msg="a real warning", path=p)
    rep = lb.update(tmp_path, [result(err, warn, path=p)], allow_add=True,
                    git=clean_git)
    doc = json.loads((tmp_path / "docs" / "lint-baseline.json").read_text())
    assert rep.written and len(doc["warnings"]) == 1
    assert doc["warnings"][0] == lb.fingerprint(p, "ok", "a real warning")


def test_update_refuses_corrupt_existing(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "lint-baseline.json").write_text("{corrupt")
    rep = lb.update(tmp_path, [], allow_add=True, git=clean_git)
    assert rep.error and "corrupt" in rep.error


def test_update_skips_repo_with_nothing_to_record(tmp_path):
    p = tmp_path / "docs" / "directives" / "x.md"
    rep = lb.update(tmp_path, [result(path=p)], allow_add=False, git=clean_git)
    assert rep.skipped and not (tmp_path / "docs" / "lint-baseline.json").exists()


# --- the CLI surface ------------------------------------------------------------


def test_usage_error_combinations():
    a = lambda **k: SimpleNamespace(**{"all": False, "new_only": False,
                                       "update_baseline": False,
                                       "allow_add": False, **k})
    assert lb.usage_error(a(update_baseline=True)) == "--update-baseline needs --all"
    assert lb.usage_error(a(all=True, update_baseline=True, new_only=True))
    assert lb.usage_error(a(allow_add=True)) == \
        "--allow-add only modifies --update-baseline"
    assert lb.usage_error(a(all=True, update_baseline=True)) is None
    assert lb.usage_error(a(new_only=True)) is None


def test_new_only_reports_only_unbaselined(tmp_path):
    p = tmp_path / "docs" / "directives" / "x.md"
    old = finding(code="old", msg="old", path=p)
    new = finding(code="fresh", msg="fresh", path=p)
    write_baseline(tmp_path, [lb.fingerprint(p, "old", "old"),
                              "gone.md|gone|gone"])
    buf = io.StringIO()
    rc = lb.new_only_out([result(old, new, path=p)], False, buf)
    out = buf.getvalue()
    assert rc == 1
    assert "fresh" in out and "old warning" not in out
    assert "(1 baselined warning(s) hidden)" in out
    assert "lint baseline: 1 fixed - run --update-baseline to drop them" in out
    buf = io.StringIO()
    rc = lb.new_only_out([result(old, path=p)], True, buf)
    assert rc == 0
    doc = json.loads(buf.getvalue())
    assert doc["new"] == 0 and doc["baselined"] == 1 and doc["fixed"] == 1


# --- contract guards ------------------------------------------------------------


def test_update_baseline_never_automatic():
    """Nothing outside the explicit CLI calls the updater - the baseline only
    ever moves when someone runs `agentflow lint --update-baseline`. Grep-style
    over the beat, doctor, dispatch and tick modules per the directive."""
    import agentflow_loop, directive_queue_mcp
    loop = Path(agentflow_loop.__file__).parent
    queue = Path(directive_queue_mcp.__file__).parent
    modules = [loop / "beat.py", loop / "beat_report.py", loop / "doctor.py",
               loop / "tick.py", loop / "daily_report.py",
               queue / "service.py",
               queue / "runner.py", queue / "tick.py"]
    banned = ("directive_lint_baseline.update", "lb.update(",
              "baseline.update(", "update_baseline(")
    offenders = {p.name: src for p in modules if p.exists()
                 for b in banned if b in (src := p.read_text(encoding="utf-8"))}
    assert offenders == {}


def test_doctor_warns_on_new_only(tmp_path, monkeypatch):
    """With a baseline, doctor's lint row fails only on NEW findings."""
    from agentflow_loop import doctor

    p = tmp_path / "DemoRepo" / "docs" / "directives" / "x.md"
    warn = finding(path=p)
    write_baseline(tmp_path / "DemoRepo",
                   [lb.fingerprint(p, warn.code, warn.message)])
    settings = SimpleNamespace(
        workspace=tmp_path, state_dir=tmp_path / "state",
        protected=frozenset(), name="cleanroom", tick_minutes=30,
        config_warnings=(), dispatch_logs=tmp_path / "state" / "dl")
    monkeypatch.setattr(doctor.accounts, "check_all", lambda st: [])
    monkeypatch.setattr(dl, "lint_all",
                        lambda *a, **k: [result(warn, path=p)])
    no_defender = lambda s: []   # live Get-MpPreference is machine state
    rows = doctor.checks(settings, defender=no_defender)
    hits = [m for ok, m in rows if m.startswith("directive lint:")]
    assert hits == ["directive lint: clean (baseline: 1)"]

    monkeypatch.setattr(dl, "lint_all",
                        lambda *a, **k: [result(warn, finding(code="fresh", msg="fresh", path=p), path=p)])
    rows = doctor.checks(settings, defender=no_defender)
    hits = [(ok, m) for ok, m in rows if m.startswith("directive lint:")]
    assert hits and hits[0][0] is False
    assert "new: 0 errors, 1 warnings" in hits[0][1]
