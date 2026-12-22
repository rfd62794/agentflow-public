"""Touches_And_Size_Lint: the `decompose-candidate` nudge honours `[lint]`
thresholds — a per-call AGENTFLOW_CONFIG read that falls back to the
decompose constants (8 criteria / 3 groups) on a missing or bad value."""

from types import SimpleNamespace

from agentflow_loop import directive_lint_decompose_checks as dc


def _lintable(tmp_path, n_criteria=9, scope="p1/**; p2/**; p3/**; p4/**"):
    """A directive over the default thresholds, inside a repo tree carrying
    its scope's files — same fixture shape as test_decompose's lint block."""
    root = tmp_path / "ws" / "DemoRepo"
    for i in range(1, 5):
        (root / f"p{i}").mkdir(parents=True, exist_ok=True)
        (root / f"p{i}" / "x.py").write_text("x = 1\n", encoding="utf-8")
    criteria = "\n".join(f"- [ ] criterion {i}" for i in range(1, n_criteria + 1))
    path = root / "docs" / "directives" / "Big_Directive.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"""# D

<!-- scope: {scope} -->

## 4. Completion criteria

{criteria}

## Report

x

<!-- queue:start -->

| Field | Value |
|---|---|
| Status | Draft |

<!-- queue:end -->
""", encoding="utf-8")
    return path


def _findings(path, tmp_path):
    ctx = SimpleNamespace(workspace_root=tmp_path / "ws", repo="")
    return dc._decompose_candidate(path.read_text(encoding="utf-8"), path, ctx)


def _config(tmp_path, body):
    cfg = tmp_path / "agentflow.toml"
    cfg.write_text(body, encoding="utf-8")
    return cfg


def test_missing_or_unreadable_config_warns_at_eight_and_three(tmp_path,
                                                              monkeypatch):
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(tmp_path / "missing.toml"))
    path = _lintable(tmp_path)
    findings = _findings(path, tmp_path)
    assert len(findings) == 1 and findings[0].level == "warning"
    assert "9 criteria (warn > 8)" in findings[0].message
    assert "4 top-level group(s) (warn > 3)" in findings[0].message
    assert findings[0].code == "decompose-candidate"


def test_configured_lint_thresholds_relax_the_nudge(tmp_path, monkeypatch):
    cfg = _config(tmp_path, "[lint]\ndecompose_criteria_warn = 20\n"
                            "decompose_packages_warn = 5\n")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    path = _lintable(tmp_path)
    assert _findings(path, tmp_path) == []


def test_a_lower_threshold_warns_earlier_and_each_key_falls_back(tmp_path,
                                                               monkeypatch):
    # criteria_warn alone configured: 5 criteria > 3 warns; packages_warn
    # absent falls back to 3 (4 groups still over it).
    cfg = _config(tmp_path, "[lint]\ndecompose_criteria_warn = 3\n")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    path = _lintable(tmp_path, n_criteria=5)
    findings = _findings(path, tmp_path)
    assert len(findings) == 1
    assert "5 criteria (warn > 3)" in findings[0].message
    assert "warn > 3" in findings[0].message


def test_a_bad_value_falls_back_to_the_default(tmp_path, monkeypatch):
    cfg = _config(tmp_path, "[lint]\ndecompose_criteria_warn = \"lots\"\n"
                            "decompose_packages_warn = 0\n")
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(cfg))
    path = _lintable(tmp_path)
    findings = _findings(path, tmp_path)
    assert len(findings) == 1
    assert "warn > 8" in findings[0].message and "warn > 3" in findings[0].message
