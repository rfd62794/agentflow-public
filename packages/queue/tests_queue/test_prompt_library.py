"""The reusable prompt library: (work_type, employee, model) templates on the
four-part contract.

Spec: Factory_Contracts_And_Employee_Registry_Directive.md section 4. The
library layers on prompt_contract's machinery - the Variant-part splice, the
invariants-verbatim check, the byte cap, the file-name key rule - so the
tests mirror test_prompt_contract's: the fixture is the exact text the
dispatcher sent before the contract existed, and the contract's first job
is still to change nothing until a template resolves.
"""

import os
import subprocess
from pathlib import Path

import pytest

from directive_queue_mcp import prompt_contract, prompt_library

FIXTURE = Path(__file__).parent / "fixtures" / "dispatch_prompt_default.txt"

#: The seeded free-lane work types - one <work_type>.md per kind under
#: prompt_library/.
SEEDS = ("review", "verify", "draft", "research", "classify", "summarize")


def _baseline() -> str:
    """The checked-in default rules body - the text every dispatch prompt
    already carries in its Variant part."""
    return (prompt_contract.VARIANTS_DIR / "default.md").read_text(
        encoding="utf-8").strip()


def _lib(tmp_path: Path) -> Path:
    """A throwaway library dir, resolved the way resolve() returns paths."""
    lib = tmp_path / "prompt_library"
    lib.mkdir()
    return lib.resolve()


def _body(marker: str = "") -> str:
    """A template body that passes the guards: every invariant verbatim,
    plus a marker so tests can see it land."""
    return " ".join(prompt_contract.INVARIANTS) + (" " + marker if marker
                                                  else "")


def _write(lib: Path, key: str, text: str) -> Path:
    """Write `text` as the template for `key` ("a/b/c" or "a/b/c.md")."""
    parts = key.split("/")
    if parts[-1].endswith(".md"):
        parts[-1] = parts[-1][:-3]
    path = lib.joinpath(*parts[:-1], parts[-1] + ".md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---- the four-level fall-through --------------------------------------------------


def test_resolve_walks_the_chain_most_specific_first(tmp_path):
    lib = _lib(tmp_path)
    deep = _write(lib, "build/devin-laptop/swe-2-high.md", "deep")
    mid = _write(lib, "build/devin-laptop.md", "mid")
    top = _write(lib, "build.md", "top")

    # Level 1: all three segments.
    assert prompt_library.resolve("build", "devin-laptop", "swe-2-high",
                                  library_dir=lib) == deep
    # Level 2: the model file misses, the employee file answers.
    assert prompt_library.resolve("build", "devin-laptop", "other-model",
                                  library_dir=lib) == mid
    assert prompt_library.resolve("build", "devin-laptop",
                                  library_dir=lib) == mid
    # Level 3: only the work type resolves.
    assert prompt_library.resolve("build", "other-emp", "any-model",
                                  library_dir=lib) == top
    assert prompt_library.resolve("build", library_dir=lib) == top
    # Level 4 - the default step: nothing resolves and None is not an error.
    assert prompt_library.resolve("nosuch", library_dir=lib) is None
    assert prompt_library.resolve(library_dir=lib) is None


def test_resolve_needs_employee_to_reach_model(tmp_path):
    lib = _lib(tmp_path)
    _write(lib, "build/devin-laptop/swe-2-high.md", "deep")
    top = _write(lib, "build.md", "top")
    # A model with no employee names no chain level - depth three is
    # reached only through the middle, so this falls to the work type.
    assert prompt_library.resolve("build", model="swe-2-high",
                                  library_dir=lib) == top


def test_prompt_ref_names_the_same_key_path(tmp_path):
    lib = _lib(tmp_path)
    mid = _write(lib, "build/devin-laptop.md", "mid")
    top = _write(lib, "build.md", "top")

    assert prompt_library.resolve(prompt_ref="build/devin-laptop",
                                  library_dir=lib) == mid
    # A ref is a key prefix: explicit arguments extend what it leaves unset.
    deep = _write(lib, "build/devin-laptop/swe-2-high.md", "deep")
    assert prompt_library.resolve(prompt_ref="build/devin-laptop",
                                  model="swe-2-high",
                                  library_dir=lib) == deep
    # And it still falls through the levels it does not name.
    assert prompt_library.resolve(prompt_ref="build/other-emp",
                                  library_dir=lib) == top


def test_prompt_ref_contradiction_and_malformed_refused(tmp_path):
    lib = _lib(tmp_path)
    _write(lib, "build.md", "top")
    with pytest.raises(prompt_contract.PromptContractError):
        prompt_library.resolve("review", prompt_ref="build",
                               library_dir=lib)
    with pytest.raises(prompt_contract.PromptContractError):
        prompt_library.resolve(prompt_ref="a/b/c/d", library_dir=lib)
    with pytest.raises(prompt_contract.PromptContractError):
        prompt_library.resolve(prompt_ref="a//b", library_dir=lib)


# ---- assemble: the splice and the miss guarantee ----------------------------------


def test_assemble_splices_the_resolved_template(tmp_path):
    lib = _lib(tmp_path)
    _write(lib, "review.md", _body("REVIEW BODY"))
    expected = FIXTURE.read_text(encoding="utf-8")
    body = _body("REVIEW BODY")
    out = prompt_library.assemble(expected, work_type="review",
                                library_dir=lib)
    assert out == expected.replace(_baseline(), body, 1)
    assert "REVIEW BODY" in out
    # The rest of the prompt - task head, report close - is untouched.
    assert out.startswith(expected.split(_baseline())[0])


def test_assemble_prefers_the_deeper_key(tmp_path):
    lib = _lib(tmp_path)
    _write(lib, "review.md", _body("SHALLOW"))
    _write(lib, "review/devin-laptop.md", _body("DEEP"))
    expected = FIXTURE.read_text(encoding="utf-8")
    out = prompt_library.assemble(expected, work_type="review",
                                employee="devin-laptop", library_dir=lib)
    assert "DEEP" in out and "SHALLOW" not in out


def test_assemble_returns_unchanged_on_miss(tmp_path):
    lib = _lib(tmp_path)
    expected = FIXTURE.read_text(encoding="utf-8")
    # The default step: no template at any level - byte-identical output.
    assert prompt_library.assemble(expected, work_type="nosuch",
                                   library_dir=lib) == expected
    # No key at all: same passthrough.
    assert prompt_library.assemble(expected, library_dir=lib) == expected
    # A resolved template still cannot splice text that never carried the
    # baseline body - the contract only swaps a region it can find.
    _write(lib, "review.md", _body("REVIEW BODY"))
    assert prompt_library.assemble("any other prompt", work_type="review",
                                   library_dir=lib) == "any other prompt"


def test_library_dir_absent_is_a_miss(tmp_path):
    expected = FIXTURE.read_text(encoding="utf-8")
    assert prompt_library.assemble(
        expected, work_type="review",
        library_dir=tmp_path / "no-such-library") == expected


# ---- the contract guards bind library files ---------------------------------------


def test_template_missing_an_invariant_is_refused(tmp_path):
    lib = _lib(tmp_path)
    _write(lib, "review.md", _body().replace(
        "never merge, rebase onto, or push to the default branch", "whatever"))
    expected = FIXTURE.read_text(encoding="utf-8")
    with pytest.raises(prompt_contract.PromptContractError):
        prompt_library.assemble(expected, work_type="review",
                                library_dir=lib)


def test_template_over_the_cap_is_refused(tmp_path):
    lib = _lib(tmp_path)
    _write(lib, "review.md", _body() + " " + "x" * (70 * 1024))
    expected = FIXTURE.read_text(encoding="utf-8")
    with pytest.raises(prompt_contract.PromptContractError, match="byte"):
        prompt_library.assemble(expected, work_type="review",
                                library_dir=lib)


def test_empty_template_is_refused(tmp_path):
    lib = _lib(tmp_path)
    _write(lib, "review.md", "")
    expected = FIXTURE.read_text(encoding="utf-8")
    with pytest.raises(prompt_contract.PromptContractError):
        prompt_library.assemble(expected, work_type="review",
                                library_dir=lib)


def test_key_segments_are_never_paths(tmp_path):
    lib = _lib(tmp_path)
    _write(lib, "review.md", _body())
    outside = tmp_path / "evil.md"
    outside.write_text(_body("EVIL"), encoding="utf-8")
    expected = FIXTURE.read_text(encoding="utf-8")

    for bad in ("../evil", "..\\evil", "a/b", "..", "evil\x00k"):
        with pytest.raises(prompt_contract.PromptContractError):
            prompt_library.assemble(expected, work_type=bad,
                                    library_dir=lib)
        with pytest.raises(prompt_contract.PromptContractError):
            prompt_library.assemble(expected, work_type="review",
                                    employee=bad, library_dir=lib)
        with pytest.raises(prompt_contract.PromptContractError):
            prompt_library.assemble(expected, work_type="review",
                                    employee="devin-laptop", model=bad,
                                    library_dir=lib)
    assert "EVIL" not in prompt_library.assemble(
        expected, work_type="review", library_dir=lib)


def test_template_symlink_cannot_escape(tmp_path):
    # The same escape a lane variant is refused for: the resolved file must
    # live inside the library dir. Where the platform grants no symlink
    # privilege a directory junction stands in, as in test_prompt_contract.
    lib = _lib(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text(_body("SMUGGLED"), encoding="utf-8")
    link = lib / "review.md"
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
        prompt_library.assemble(expected, work_type="review",
                                library_dir=lib)


# ---- the seeded templates ----------------------------------------------------------


def test_every_work_type_has_a_template():
    assert sorted(SEEDS) == sorted(prompt_library.WORK_TYPES)
    for work_type in SEEDS:
        path = prompt_library.LIBRARY_DIR / f"{work_type}.md"
        assert path.is_file(), f"missing template for {work_type}"
        assert prompt_library.resolve(work_type) == path.resolve()


def test_seeded_templates_pass_the_contract(tmp_path):
    expected = FIXTURE.read_text(encoding="utf-8")
    for work_type in SEEDS:
        out = prompt_library.assemble(expected, work_type=work_type)
        # A seeded template resolves and splices - never a miss, never a
        # refusal, and it lands in place of the baseline body only.
        assert out != expected, f"{work_type}: template did not resolve"
        assert out.startswith(expected.split(_baseline())[0])


def test_seeded_templates_carry_the_weak_model_rules():
    for work_type in SEEDS:
        text = (prompt_library.LIBRARY_DIR / f"{work_type}.md").read_text(
            encoding="utf-8")
        # Format instructions at the END: the last paragraph is the output
        # contract, inline - the model is told the shape, not where to read it.
        last_block = [b for b in text.strip().split("\n\n") if b.strip()][-1]
        assert last_block.startswith("Output contract"), work_type
        # JSON-extraction tolerance: fenced or embedded, anywhere in the reply.
        assert "anywhere in the reply" in last_block, work_type
        # Short-token-floor awareness: the template itself says keep it short.
        assert "short" in text.lower(), work_type
        # The refusal at template review: no strict-position or "JSON only"
        # demands - free-tier models cannot hold them.
        low = text.lower()
        for banned in ("json only", "only json", "and nothing else",
                       "no prose before or after"):
            assert banned not in low, f"{work_type}: {banned!r} is refused"


def test_extract_block_tolerates_a_weak_model_reply():
    # Mid-prose, fenced or bare, position never matters; the last qualifying
    # object wins.
    assert prompt_library.extract_block(
        'looks fine.\n```json\n{"verdict": "MERGE"}\n```\ntail',
        required=("verdict",)) == {"verdict": "MERGE"}
    assert prompt_library.extract_block(
        'prose {"verdict": "FLAG", "issues": ["x"]} more',
        required=("verdict",)) == {"verdict": "FLAG", "issues": ["x"]}
    assert prompt_library.extract_block(
        '{"verdict": "MERGE"} then {"verdict": "NEEDS_CHANGES"}',
        required=("verdict",)) == {"verdict": "NEEDS_CHANGES"}
    # The block carrying the required keys is the answer wherever it nests:
    # a wrapper object's own fields do not mask the contract inside it.
    assert prompt_library.extract_block('{"a": {"verdict": "ok"}}',
                                        required=("verdict",)) == \
        {"verdict": "ok"}
    # A reply with no qualifying object extracts nothing - never a guess.
    assert prompt_library.extract_block("no json at all") is None
    assert prompt_library.extract_block('{"unrelated": 1}',
                                        required=("verdict",)) is None
    assert prompt_library.extract_block("{broken", required=()) is None
    assert prompt_library.extract_block(None) is None
