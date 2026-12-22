"""The loop's prompts live in prompt_defs/*.md (catalog PromptSpecs); the constants read them."""

from agentflow_agents import specs

from agentflow_loop import directive_text, headless, prompts, specialists


def test_every_prompt_file_is_a_valid_prompt_manifest():
    names = sorted(p.stem for p in prompts.DIR.glob("*.md"))
    assert names == ["builder-rules", "headless-contract", "review-branch",
                     "review-verdict", "summarize-dead-run", "verify-run-report"]
    for p in prompts.DIR.glob("*.md"):
        spec = specs.load_manifest(p)
        assert spec.kind == "prompt" and spec.name == p.stem
        assert spec.body.rstrip("\n") == prompts.text(p.stem)


def test_the_constants_are_the_files():
    assert directive_text.RULES == prompts.text("builder-rules")
    assert directive_text.RULES.startswith("## Rules for this run")
    assert directive_text.RULES.endswith("do not invent work to do.")
    assert specialists.SUMMARIZE_PROMPT.endswith("Log tail:\n{tail}")
    assert specialists.VERIFY_PROMPT.endswith("one line.\n{tail}")
    assert headless._TASKS["review"] == prompts.text("review-branch")
    assert headless._TASKS["review-verdict"] == prompts.text("review-verdict")
    assert headless._CONTRACT.startswith("Do not modify any files;")


def test_text_is_the_body_byte_for_byte(tmp_path, monkeypatch):
    monkeypatch.setattr(prompts, "DIR", tmp_path)
    prompts.text.cache_clear()
    (tmp_path / "a.md").write_text("---\nkind: prompt\n---\nline one\n\nline {x}\n", encoding="utf-8")
    try:
        assert prompts.text("a") == "line one\n\nline {x}"
    finally:
        prompts.text.cache_clear()
