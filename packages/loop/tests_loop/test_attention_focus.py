"""attention_focus: the hard/hyper collapse over focus.order (hyper-focus spec §2.2).

`collapse` is the pure second stage - ordering is delegated to
`agentflow_board.focus.order`, never reimplemented - and `tick._focus_collapse`
is the level gate that only lets it run at `hard`/`hyper`. The wired surface is
`tick.decisions_pass`: the ranked digest every attention surface shares.
"""

from datetime import datetime
from types import SimpleNamespace

from agentflow_board import focus
from agentflow_loop import attention_focus, focus_state, tick

NOW = datetime(2026, 9, 26, 12, 0)


# --------------------------------------------------------------------------- collapse


def items(*repos):
    return [{"repo": r, "i": i} for i, r in enumerate(repos)]


def repo_of(d):
    return d["repo"]


def test_collapse_delegates_the_ordering_to_focus_order(monkeypatch):
    """family-first comes FROM focus.order's output: a spy that returns the list
    reversed shows collapse keeps the delegate's order, not the input's."""
    calls = []
    monkeypatch.setattr(focus, "order",
                        lambda it, ro, repos: calls.append(list(it))
                        or list(reversed(it)))
    kept, line = attention_focus.collapse(items("A", "B", "C"), repo_of, {"b", "c"})
    assert calls == [[{"repo": "A", "i": 0}, {"repo": "B", "i": 1},
                      {"repo": "C", "i": 2}]]
    assert [d["repo"] for d in kept] == ["C", "B"]          # reversed, not input order
    assert line == attention_focus.COLLAPSED.format(n=1)


def test_zero_excluded_returns_everything_and_no_line():
    kept, line = attention_focus.collapse(items("A", "B"), repo_of, {"a", "b"})
    assert [d["repo"] for d in kept] == ["A", "B"]
    assert line is None


def test_one_excluded_item_becomes_a_single_line():
    kept, line = attention_focus.collapse(items("A", "B"), repo_of, {"a"})
    assert [d["repo"] for d in kept] == ["A"]
    assert line == attention_focus.COLLAPSED.format(n=1)
    assert "1 other item(s)" in line


def test_many_excluded_items_become_one_counted_line():
    kept, line = attention_focus.collapse(items("F", "X", "Y", "Z"), repo_of, {"f"})
    assert [d["repo"] for d in kept] == ["F"]
    assert line == attention_focus.COLLAPSED.format(n=3)
    assert "3 other item(s)" in line


def test_an_empty_family_is_a_straight_passthrough(monkeypatch):
    """off/soft callers and callers with no resolved family touch nothing -
    focus.order is not even invoked."""
    monkeypatch.setattr(focus, "order",
                        lambda *a: (_ for _ in ()).throw(
                            AssertionError("order must not run for an empty family")))
    src = items("A", "B")
    kept, line = attention_focus.collapse(src, repo_of, set())
    assert kept == src and line is None


def test_family_matching_is_case_insensitive():
    kept, line = attention_focus.collapse(items("FamRepo", "Other"), repo_of,
                                          {"famrepo"})
    assert [d["repo"] for d in kept] == ["FamRepo"]
    assert "1 other item(s)" in line


# --------------------------------------------------------------------------- the level gate


def board_yaml(tmp_path, focus_name=None):
    """A board whose focus project owns folder `Fam`; project Other owns `Other`."""
    path = tmp_path / "projects.yaml"
    lines = [f"focus: {focus_name}"] if focus_name else []
    lines += ["projects:",
              "  - {name: Fam, tier: active, repo: me/Fam}",
              "  - {name: Other, tier: active, repo: me/Other}"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def settings_for(tmp_path, focus_name=None):
    sd = tmp_path / "state"
    return SimpleNamespace(
        name="t", state_dir=sd, log_file=sd / "agentflow.log",
        board_file=board_yaml(tmp_path, focus_name), board_focus_local=(),
        decisions_file=sd / "decisions.json",
        decisions_sent=sd / "decisions.sent")


def d(repo, title, status="Blocked", n=0):
    return SimpleNamespace(repo=repo, title=title, status=status, n=n, file="x.md",
                           branch="b", waiting_on=())


def test_off_and_soft_leave_the_digest_alone(tmp_path):
    rows = [d("Fam", "family"), d("Other", "other")]
    off = settings_for(tmp_path)                              # no board.focus -> off
    assert tick._focus_collapse(off, rows, NOW) == (rows, None)
    soft = settings_for(tmp_path, focus_name="Fam")           # focused, no record -> soft
    assert tick._focus_collapse(soft, rows, NOW) == (rows, None)


def test_hard_and_hyper_collapse_the_non_family_rows(tmp_path):
    for level in ("hard", "hyper"):
        st = settings_for(tmp_path, focus_name="Fam")
        focus_state.set_level(st, level, set_by="test", now=NOW)
        kept, line = tick._focus_collapse(
            st, [d("Other", "other"), d("Fam", "family")], NOW)
        assert [x.repo for x in kept] == ["Fam"]              # family first, rest folded
        assert line == attention_focus.COLLAPSED.format(n=1)


def test_an_unreadable_focus_never_loses_the_digest(tmp_path):
    st = settings_for(tmp_path, focus_name="Fam")
    focus_state.set_level(st, "hyper", set_by="test", now=NOW)
    st.board_file.unlink()                                    # the board vanished mid-tick
    rows = [d("Fam", "family"), d("Other", "other")]
    assert tick._focus_collapse(st, rows, NOW) == (rows, None)


# --------------------------------------------------------------------------- the wired surface


def directives(tmp_path, *specs):
    """`deps.directives()` rows in the scanner's shape: (repo, file, status, title)."""
    out = []
    for repo, name, status, title in specs:
        path = tmp_path / name
        path.write_text(f"# {title}\n", encoding="utf-8")
        out.append(SimpleNamespace(repo=repo, path=path, queue_label=status,
                                   title=title, branch="b", depends_on=()))
    return out


def digest(st, deps, now=NOW):
    sent = {}
    out = tick.decisions_pass(st, deps, now,
                              lambda text, **kw: sent.update(kw) or "sent")
    return out, sent


def test_decisions_pass_collapses_the_digest_at_hyper(tmp_path):
    st = settings_for(tmp_path, focus_name="Fam")
    focus_state.set_level(st, "hyper", set_by="test", now=NOW)
    deps = SimpleNamespace(directives=lambda: directives(
        tmp_path, ("Fam", "F.md", "Blocked", "family work"),
                  ("Other", "O.md", "Blocked", "other work"),
                  ("Other", "P.md", "Blocked", "more work")))
    out, sent = digest(st, deps)
    assert out["sent"]
    msg = sent["message"]
    assert "family work" in msg.affects
    assert "other work" not in msg.affects and "more work" not in msg.affects
    assert "2 other item(s)" in msg.affects
    assert msg.what == "1 waiting on you"


def test_decisions_pass_at_soft_sends_the_full_digest(tmp_path):
    st = settings_for(tmp_path, focus_name="Fam")             # focused but soft
    deps = SimpleNamespace(directives=lambda: directives(
        tmp_path, ("Fam", "F.md", "Blocked", "family work"),
                  ("Other", "O.md", "Blocked", "other work")))
    out, sent = digest(st, deps)
    assert out["sent"]
    affects = sent["message"].affects
    assert "family work" in affects and "other work" in affects
    assert "other item(s)" not in affects


def test_the_collapsed_line_is_part_of_the_fingerprint(tmp_path):
    """A digest that only changes because the fold changed still sends - the
    collapsed count is fingerprinted with the rows."""
    st = settings_for(tmp_path, focus_name="Fam")
    focus_state.set_level(st, "hyper", set_by="test", now=NOW)
    deps = SimpleNamespace(directives=lambda: directives(
        tmp_path, ("Fam", "F.md", "Blocked", "family work"),
                  ("Other", "O.md", "Blocked", "other work")))
    out, _ = digest(st, deps)
    assert out["sent"]
    deps.directives = lambda: directives(
        tmp_path, ("Fam", "F.md", "Blocked", "family work"))
    out2, sent2 = digest(st, deps, NOW)
    # same family row, but the fold shrank from 1 to 0 - that is a new digest
    assert out2["sent"]
    assert "other item(s)" not in sent2["message"].affects
