"""Build the trimmed LiteLLM context-window extract the free lane's cross-check reads.

    uv run python scripts/make_litellm_context_windows.py SRC.json --tag v1.113.3 \
        --commit <40-hex> [--fetched YYYY-MM-DD] [--license LICENSE] [--out-dir DIR]

OSS_Ledger_Cross_Checks_Directive, part 3. SRC.json is `model_prices_and_context_window.json`
downloaded by hand from the BerriAI/litellm git repo at a pinned release tag, e.g.
https://raw.githubusercontent.com/BerriAI/litellm/<tag>/model_prices_and_context_window.json
(and the repo's root LICENSE beside it). This script never fetches anything and never
imports the litellm package (on the avoid list: its PyPI releases were compromised twice
in 2026); it only reads the data file and writes:

- `litellm_context_windows.json` - source, tag, commit and the upstream file's sha256,
  the MIT notice, and per model id: provider, max_input_tokens, max_output_tokens. Only
  chat-type entries of the providers the free lane lists models for are kept.
- `litellm_context_windows.json.sha256` - the extract's own digest (sha256sum format),
  checked by agentflow_free.litellm_context on every load.
- `litellm_context_windows.LICENSE` - the upstream LICENSE, verbatim, when --license is given.

A refresh is a reviewed PR: re-run this on a newer tag's file and commit all three.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

#: LiteLLM `litellm_provider` values kept: the providers agentflow_free.inventory
#: fetches model lists from (openrouter, groq, gemini, vercel -> vercel_ai_gateway).
PROVIDERS = ("openrouter", "groq", "gemini", "vercel_ai_gateway")
MODES = ("chat", "responses", "completion")
DEFAULT_OUT = Path(__file__).resolve().parents[1] / "packages" / "free" / "agentflow_free" / "data"
NAME = "litellm_context_windows"


def _int(value) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def extract(data: dict, providers=PROVIDERS) -> dict[str, dict]:
    """{model id: {provider, max_input_tokens, max_output_tokens}} for chat-type
    entries of `providers` that carry a max_input_tokens."""
    out = {}
    for key, entry in sorted((data or {}).items()):
        if not isinstance(entry, dict) or entry.get("litellm_provider") not in providers:
            continue
        if entry.get("mode") not in MODES or _int(entry.get("max_input_tokens")) is None:
            continue
        out[key] = {"provider": entry["litellm_provider"],
                    "max_input_tokens": _int(entry.get("max_input_tokens")),
                    "max_output_tokens": _int(entry.get("max_output_tokens"))}
    return out


def build(src: Path, tag: str, commit: str, fetched: str, license_text: str) -> dict:
    raw = src.read_bytes()
    return {
        "source": "BerriAI/litellm model_prices_and_context_window.json",
        "tag": tag, "commit": commit, "fetched": fetched,
        "upstream_sha256": hashlib.sha256(raw).hexdigest(),
        "license": "MIT",
        "license_notice": license_text.strip(),
        "providers": list(PROVIDERS),
        "models": extract(json.loads(raw.decode("utf-8"))),
    }


def write(doc: dict, out_dir: Path, license_text: str | None = None) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{NAME}.json"
    body = json.dumps(doc, indent=1, sort_keys=True, ensure_ascii=True) + "\n"
    path.write_bytes(body.encode("utf-8"))
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    (out_dir / f"{NAME}.json.sha256").write_text(f"{digest}  {NAME}.json\n", encoding="utf-8")
    if license_text is not None:
        (out_dir / f"{NAME}.LICENSE").write_text(license_text, encoding="utf-8")
    return path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="make_litellm_context_windows")
    parser.add_argument("src", type=Path)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--fetched", default="")
    parser.add_argument("--license", type=Path, default=None)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    license_text = args.license.read_text(encoding="utf-8") if args.license else None
    if license_text is None or "MIT License" not in license_text:
        print("refusing: pass the upstream LICENSE (--license); it must carry the MIT notice",
              file=sys.stderr)
        return 2
    mit = license_text[license_text.index("MIT License"):]
    doc = build(args.src, args.tag, args.commit, args.fetched, mit)
    path = write(doc, args.out_dir, license_text)
    print(f"{path}: {len(doc['models'])} models from {args.tag} ({args.commit[:12]}), "
          f"upstream sha256 {doc['upstream_sha256']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
