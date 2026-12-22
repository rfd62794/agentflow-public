"""The reusable prompt library - keyed templates for dispatched work.

Spec: docs/directives/Factory_Contracts_And_Employee_Registry_Directive.md
section 4 ("Reusable prompt library"; the spec file lives on branch
directive/factory-contracts). Owner wording made concrete: "reusable
prompts per role, model, provider, lane, step, whatever works best" - one
template per (work_type, employee, model) key.

The substrate is the existing four-part contract
(docs/prompts/CONTRACT.md), organized and extended, never replaced: a
library template plays the Variant part exactly the way
docs/prompts/variants/<lane>.md does - the resolved file's text is spliced
into the dispatch prompt in place of the default rules body, under the same
guards prompt_contract enforces (the invariants verbatim, the 64 KB cap, a
key segment that is a file name never a path).

One template file per key, resolved by ordered fall-through:

    <work_type>/<employee>/<model>.md   e.g. build/devin-laptop/swe-2-high
    <work_type>/<employee>.md           e.g. build/devin-laptop
    <work_type>.md                      e.g. build
    (no file)                           the default step

The default step is docs/prompts/variants/default.md equivalent: its text
is already the rules body inside the assembled prompt, so a miss returns
the input byte-identical - today's dispatch prompt until a real template
ships. A miss falls through, never fails; a malformed key or a template
that breaks the contract is refused at assembly. A model with no employee
names no chain level - depth three is reached only through the middle.

A work order's prompt_ref ("build/devin-laptop") names the same key path;
absent, the library resolves from the order's (work_type, assigned_employee,
dispatch model) fields. parse_ref and the resolve/assemble arguments share
the one chain.
"""

from __future__ import annotations

import json
from pathlib import Path

from directive_queue_mcp import prompt_contract

#: The template directory: <work_type>.md at top, <work_type>/<employee>.md
#: one level down, <work_type>/<employee>/<model>.md at the deepest. Under
#: the package like agentflow_loop's prompt_defs, so a template ships with
#: the code it tunes to every install - the same posture VARIANTS_DIR takes
#: for the lane files.
LIBRARY_DIR = Path(__file__).resolve().parent

#: A template file's size ceiling - the same cap a lane variant answers to.
MAX_TEMPLATE_BYTES = prompt_contract.MAX_VARIANT_BYTES

#: The seeded work types - the free-lane kinds in use
#: (agentflow_free.routing.DEFAULT_ROUTES plus research, which the agent
#: defs already name). One <work_type>.md each inside LIBRARY_DIR.
WORK_TYPES = ("review", "verify", "draft", "research", "classify",
              "summarize")


def _segment(value, what: str) -> str:
    """One key segment, held to the variant lane's file-name rule: a bare
    [A-Za-z0-9._-] name, never a path - '..', separators, drives and NUL
    refuse before a path is ever built."""
    seg = str(value)
    if not prompt_contract._LANE_RE.fullmatch(seg) or ".." in seg:
        raise prompt_contract.PromptContractError(
            f"prompt-library {what} {seg!r} is not a file name - expected "
            "[A-Za-z0-9._-]+ with no '..' and no path separators")
    return seg


def parse_ref(prompt_ref: str) -> tuple[str, ...]:
    """A work order's prompt_ref -> the key segments it names, each held to
    the file-name rule: "build/devin-laptop" -> ("build", "devin-laptop").
    More segments than the chain's three levels is refused - a ref naming
    something the lookup cannot reach is malformed, not a miss."""
    parts = str(prompt_ref).split("/")
    if len(parts) > 3:
        raise prompt_contract.PromptContractError(
            f"prompt_ref {prompt_ref!r} has {len(parts)} segments - the key "
            "chain is work_type[/employee[/model]], three at most")
    return tuple(_segment(p, "prompt_ref segment") for p in parts)


def _key_parts(work_type, employee, model, prompt_ref) -> tuple:
    """The validated (work_type, employee, model) the chain runs on.

    prompt_ref's segments fill the leading positions the explicit arguments
    leave unset - a ref is a key prefix. A ref segment that contradicts an
    explicit argument is refused: two spellings of one key must agree, and
    disagreeing is a config bug, never a silent pick. Every provided
    segment is held to the file-name rule whether the chain reaches it or
    not (a model with no employee names no level)."""
    out = [work_type, employee, model]
    if prompt_ref is not None:
        for i, part in enumerate(parse_ref(prompt_ref)):
            if out[i] is None:
                out[i] = part
            elif str(out[i]) != part:
                raise prompt_contract.PromptContractError(
                    f"prompt_ref {prompt_ref!r} names {part!r} but the "
                    f"key's segment {i} is {out[i]!r} - a contradictory "
                    "key is refused")
    for i, value in enumerate(out):
        if value is not None:
            out[i] = _segment(value, ("work_type", "employee", "model")[i])
    return tuple(out)


def resolve(work_type=None, employee=None, model=None, *, prompt_ref=None,
            library_dir=None) -> Path | None:
    """The most specific template file the key resolves to, else None.

    None is the default step, not an error - assemble turns it into the
    byte-identical passthrough the spec's miss guarantee names. A segment
    that is not a bare file name is refused, and a key whose resolved path
    leaves the library directory is refused: a checked-in symlink cannot
    smuggle a template in from outside."""
    work_type, employee, model = _key_parts(work_type, employee, model,
                                            prompt_ref)
    if work_type is None:
        return None
    root = (Path(library_dir) if library_dir is not None
            else LIBRARY_DIR).resolve()
    keys = []
    if employee is not None and model is not None:
        keys.append((work_type, employee, model))
    if employee is not None:
        keys.append((work_type, employee))
    keys.append((work_type,))
    for key in keys:
        path = root.joinpath(*key[:-1], f"{key[-1]}.md").resolve()
        if not path.is_relative_to(root):
            raise prompt_contract.PromptContractError(
                f"prompt-library key {'/'.join(key)!r} resolves outside "
                f"{root} - refused")
        if path.is_file():
            return path
    return None


def assemble(directive_text: str, *, work_type=None, employee=None,
             model=None, prompt_ref=None, library_dir=None,
             variants_dir=None) -> str:
    """`directive_text` with the Variant part swapped for the resolved
    library template - prompt_contract.assemble's splice under the
    library's four-level key.

    Returns-unchanged-on-miss, specified: the input comes back
    byte-identical when no key is given (no work_type, no prompt_ref), when
    the chain resolves no file at any level (the default step - the
    baseline body is already the prompt's Variant part), or when the text
    does not carry the baseline body to swap. A resolved file is guarded
    exactly as a lane variant is: over MAX_TEMPLATE_BYTES it is refused, an
    invariant absent or altered is refused, and a non-UTF-8 file fails its
    read - PromptContractError / UnicodeDecodeError, the same refusal
    surface callers of prompt_contract.assemble already catch. Pure: files
    are read, never written."""
    path = resolve(work_type, employee, model, prompt_ref=prompt_ref,
                   library_dir=library_dir)
    if path is None:
        return directive_text
    if path.stat().st_size > MAX_TEMPLATE_BYTES:
        raise prompt_contract.PromptContractError(
            f"template {path} is over the {MAX_TEMPLATE_BYTES}-byte cap - "
            "a file that size was never a prompt body; refused, never "
            "spliced")
    body = path.read_text(encoding="utf-8").strip()
    prompt_contract._check_invariants(body, path)
    root = (Path(variants_dir) if variants_dir is not None
            else prompt_contract.VARIANTS_DIR)
    return prompt_contract._splice(directive_text, body, root)


def extract_block(text: str, required: tuple[str, ...] = ()) -> dict | None:
    """The contract JSON object in a model reply, wherever the model put it.

    The reader-side half of the library's JSON-extraction-tolerance rule:
    a fenced ```json block or a bare object counts, mid-prose counts,
    position never matters; only a decodable object carrying every key in
    `required` does. The last qualifying object wins - the convention
    headless.parse_result and review_step.salvage_result already keep, so a
    model's restated or corrected block supersedes an earlier one. Same
    raw_decode scan agentflow_agents.runner._json_object performs: cheap
    models wrap answers in prose, so scan, never demand the whole body
    parse."""
    text = text or ""
    found = None
    start = text.find("{")
    while start != -1:
        try:
            data, _ = json.JSONDecoder().raw_decode(text, start)
        except (json.JSONDecodeError, ValueError):
            data = None
        if isinstance(data, dict) and all(k in data for k in required):
            found = data
        start = text.find("{", start + 1)
    return found
