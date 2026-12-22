"""The four-part prompt contract: per-lane variants, invariants enforced.

The captured fixture under fixtures/ is the exact text the dispatcher sent
before the contract existed; the contract's first job is to change nothing
until a lane's first variant ships.
"""

import os
import subprocess
from pathlib import Path

import pytest

from directive_queue_mcp import prompt_contract, runner, shell_rules

FIXTURE = Path(__file__).parent / "fixtures" / "dispatch_prompt_default.txt"


def _prompt(**kw):
    return runner.build_prompt(Path("d.md"), "DemoRepo", "d.md",
                               "directive/demo-d", Path("wt"), **kw)


def _rules_body() -> str:
    """The text docs/prompts/variants/default.md carries - the constants'
    order in runner.build_prompt, verbatim."""
    return " ".join([runner.ONE_COMMAND_RULE, runner.NO_SERVERS_RULE,
                     runner.ENVIRONMENT_FACTS, runner.PROBE_RULE,
                     runner.TEST_RUNNER_RULE, runner.SUBTASKS_RULE,
                     runner.SCRATCH_RULE, runner.SERIAL_ON_RISK_RULE,
                     shell_rules.shell_rules_block()])


def _variants(tmp_path: Path) -> tuple[Path, str]:
    """A throwaway variants dir seeded with the checked-in default."""
    vdir = tmp_path / "variants"
    vdir.mkdir()
    default = (prompt_contract.VARIANTS_DIR / "default.md").read_text(
        encoding="utf-8")
    (vdir / "default.md").write_text(default, encoding="utf-8")
    return vdir, default.strip()


def test_default_byte_identical():
    # With the checked-in default variant, with no variants dir at all, and
    # for a lane with no file of its own, the assembled prompt is the exact
    # text the dispatcher sent before the contract existed.
    expected = FIXTURE.read_text(encoding="utf-8")
    assert _prompt() == expected
    assert _prompt(variants_dir=Path("no-such-variants-dir")) == expected
    assert _prompt(lane="opus") == expected


def test_default_variant_is_the_current_body():
    # default.md is the pre-contract rules body moved verbatim - the same
    # constants, in the same order, nothing reworded.
    assert (prompt_contract.VARIANTS_DIR / "default.md").read_text(
        encoding="utf-8").strip() == _rules_body()


def test_variant_scope_and_invariants(tmp_path):
    vdir, body = _variants(tmp_path)
    # A lane variant must carry every invariant verbatim - including the
    # default-branch push refusal that lives in the prompt's task head.
    push = "never merge, rebase onto, or push to the default branch."
    tail = "Haiku lane: keep the final report to three lines."
    (vdir / "haiku.md").write_text(body + " " + push + " " + tail,
                                   encoding="utf-8")

    expected = FIXTURE.read_text(encoding="utf-8")

    # Other lanes - and no lane - still get the default body, untouched.
    assert _prompt(lane="opus", variants_dir=vdir) == expected
    assert _prompt(lane=None, variants_dir=vdir) == expected

    # The haiku prompt is the default with exactly its body swapped for the
    # lane file's text - task head and report close untouched.
    haiku = _prompt(lane="haiku", variants_dir=vdir)
    assert haiku == expected.replace(body, body + " " + push + " " + tail, 1)
    assert tail in haiku

    # A variant that drops the push invariant is refused the same as one
    # that drops a body rule.
    (vdir / "sonnet.md").write_text(body + " " + tail, encoding="utf-8")
    with pytest.raises(prompt_contract.PromptContractError):
        prompt_contract.assemble(expected, lane="sonnet", variants_dir=vdir)

    # A variant that drops an invariant is refused at the contract seam -
    # and the dispatch degrades to the default body with the refusal noted,
    # never a dead run and never the weakened body.
    (vdir / "opus.md").write_text(
        body.replace(runner.ONE_COMMAND_RULE,
                     "Run the commands however you like."),
        encoding="utf-8")
    with pytest.raises(prompt_contract.PromptContractError):
        prompt_contract.assemble(expected, lane="opus", variants_dir=vdir)
    notes = []
    assert _prompt(lane="opus", variants_dir=vdir,
                   variant_notes=notes) == expected
    assert len(notes) == 1
    assert "variant opus unusable" in notes[0] and "default used" in notes[0]


def test_assemble_is_pure_on_foreign_text(tmp_path):
    # Text that never carried the default body is returned unchanged - the
    # contract only swaps a region it can find.
    vdir, body = _variants(tmp_path)
    (vdir / "haiku.md").write_text(
        body + " never merge, rebase onto, or push to the default branch. extra",
        encoding="utf-8")
    assert prompt_contract.assemble("any other prompt", lane="haiku",
                                    variants_dir=vdir) == "any other prompt"


def test_lane_is_never_a_path(tmp_path):
    # The lane names a file inside variants/, nothing more: `../evil` would
    # otherwise resolve to tmp_path/evil.md and splice a file from outside
    # the variants directory into every prompt on that lane.
    vdir, body = _variants(tmp_path)
    (tmp_path / "evil.md").write_text(
        body + " never merge, rebase onto, or push to the default branch. "
               "EVIL BODY", encoding="utf-8")
    expected = FIXTURE.read_text(encoding="utf-8")

    for bad in ("../evil", "..\\evil", "a/b", "..", "evil\x00lane"):
        with pytest.raises(prompt_contract.PromptContractError):
            prompt_contract.assemble(expected, lane=bad, variants_dir=vdir)
        notes = []
        assert _prompt(lane=bad, variants_dir=vdir,
                       variant_notes=notes) == expected
        assert len(notes) == 1 and "default used" in notes[0]
    assert "EVIL BODY" not in _prompt(lane="../evil", variants_dir=vdir)


def test_variant_symlink_cannot_escape(tmp_path):
    # A checked-in symlink is no way around the directory rule either: the
    # resolved file must live inside variants/. Where the platform grants no
    # symlink privilege a directory junction stands in - mklink /J needs
    # none on Windows, and it resolves out of variants/ just the same.
    vdir, body = _variants(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text(
        body + " never merge, rebase onto, or push to the default branch. "
               "SMUGGLED", encoding="utf-8")
    link = vdir / "haiku.md"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        if os.name != "nt":
            raise
        outside_dir = tmp_path / "outside_dir"
        outside_dir.mkdir()
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link),
                        str(outside_dir)],
                       capture_output=True, text=True, check=True)
    expected = FIXTURE.read_text(encoding="utf-8")
    with pytest.raises(prompt_contract.PromptContractError):
        prompt_contract.assemble(expected, lane="haiku", variants_dir=vdir)
    notes = []
    assert _prompt(lane="haiku", variants_dir=vdir,
                   variant_notes=notes) == expected
    assert len(notes) == 1 and "default used" in notes[0]


def test_broken_variants_degrade_to_the_default(tmp_path):
    # A variant that is oversized, undecodable or empty must never reach a
    # dispatch prompt - and must never kill the dispatch either. The run
    # falls back to the default body and the reason rides variant_notes so
    # _dispatch can record it on the queue's own log line.
    vdir, body = _variants(tmp_path)
    expected = FIXTURE.read_text(encoding="utf-8")
    push = " never merge, rebase onto, or push to the default branch."

    # Over the 64 KB cap: refused before a byte of it is spliced in.
    (vdir / "big.md").write_text(body + push + " " + "x" * (70 * 1024),
                                 encoding="utf-8")
    with pytest.raises(prompt_contract.PromptContractError, match="byte"):
        prompt_contract.assemble(expected, lane="big", variants_dir=vdir)
    notes = []
    assert _prompt(lane="big", variants_dir=vdir,
                   variant_notes=notes) == expected
    assert "variant big unusable" in notes[0]

    # Not UTF-8 at all: the decode error degrades the same way.
    (vdir / "binary.md").write_bytes(b"\xff\xfe\x00\x01" + b"x" * 64)
    with pytest.raises(UnicodeDecodeError):
        prompt_contract.assemble(expected, lane="binary", variants_dir=vdir)
    notes = []
    assert _prompt(lane="binary", variants_dir=vdir,
                   variant_notes=notes) == expected
    assert "variant binary unusable" in notes[0]

    # An empty variant has no invariants to check - refused, degraded.
    (vdir / "empty.md").write_text("", encoding="utf-8")
    notes = []
    assert _prompt(lane="empty", variants_dir=vdir,
                   variant_notes=notes) == expected
    assert "variant empty unusable" in notes[0]

    # Even a broken DEFAULT is not fatal: the untouched prompt ships.
    (vdir / "default.md").write_bytes(b"\xff\xfe\x00\x01")
    notes = []
    assert _prompt(lane=None, variants_dir=vdir,
                   variant_notes=notes) == expected
    assert "default used" in notes[0]
