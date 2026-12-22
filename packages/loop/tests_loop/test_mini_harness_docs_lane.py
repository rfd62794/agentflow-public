"""The mini harness docs and link check lane (mh-docs, lane L4):
docs/directives/GCP_Lanes_Docs_Check_Job_Directive.md, plan
docs/plans/2026-12-13-gcp-lanes-plan.md.

Fakes only: the worker runs against a fake opener (no network), no Docker, no gcloud. The
directive lint step runs for real on small packed trees with no `.git`, under the lane's
checked-in lint-only config."""

import hashlib
import importlib.util
import io
import json
import re
import sys
import tarfile
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
INFRA = ROOT / "infra"
MH_ROOT = INFRA / "mini-harness"
DOCS = MH_ROOT / "lanes" / "docs"
LINT = MH_ROOT / "lanes" / "lint"
APPROVAL = INFRA / "harness" / "g0" / "approval.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ce = _load("mh_cost_estimate_docs", MH_ROOT / "cost_estimate.py")
ru = _load("mh_docs_run_unit", DOCS / "run_unit.py")
lc = _load("mh_docs_link_check", DOCS / "link_check.py")


# ---- link_check.py -----------------------------------------------------------------------

def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return tmp_path


def test_a_good_relative_link_image_folder_and_anchor_pass(tmp_path):
    root = _tree(tmp_path, {
        "README.md": "See [the guide](docs/GUIDE.md), [setup](docs/GUIDE.md#first-steps), "
                     "![logo](img/logo.png), [docs](docs/) and [top](#readme).\n# Readme\n",
        "docs/GUIDE.md": "# Guide\n\n## First steps\n\nBack [home](../README.md 'title') "
                         "and [root](/README.md).\n",
        "img/logo.png": "x",
    })
    findings, external = lc.check(root, ["README.md", "docs/GUIDE.md"])
    assert findings == [] and external == []


def test_a_missing_file_is_a_finding_with_its_line(tmp_path):
    root = _tree(tmp_path, {"a.md": "fine\n\nsee [b](missing/b.md)\n"})
    findings, _ = lc.check(root, ["a.md"])
    assert findings == [{"file": "a.md", "line": 3, "target": "missing/b.md",
                         "reason": "no such file or folder"}]


def test_a_bad_anchor_is_a_finding(tmp_path):
    root = _tree(tmp_path, {"a.md": "[x](b.md#nope) [y](b.md#real-heading) [z](#gone)\n",
                            "b.md": "# Real heading\n"})
    findings, _ = lc.check(root, ["a.md"])
    assert [(f["target"], f["reason"]) for f in findings] == [
        ("b.md#nope", "no such heading or anchor"), ("#gone", "no such heading or anchor")]


def test_a_link_above_the_root_is_a_finding(tmp_path):
    root = _tree(tmp_path / "tree", {"docs/a.md": "[up](../../outside.md) [ok](../b.md)\n",
                                     "b.md": "b\n"})
    (tmp_path / "outside.md").write_text("exists, but outside the tree\n")
    findings, _ = lc.check(root, ["docs/a.md"])
    assert [(f["target"], f["reason"]) for f in findings] == [
        ("../../outside.md", "outside the tree")]


def test_external_links_are_listed_never_fetched(tmp_path, monkeypatch):
    import socket
    import urllib.request

    def no_network(*a, **k):
        raise AssertionError("link_check opened a connection")

    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    root = _tree(tmp_path, {"a.md": "[x](https://example.com/p) <http://example.org> "
                                    "[m](mailto:someone)\n[r]: https://example.net/r\n"})
    findings, external = lc.check(root, ["a.md"])
    assert findings == []
    assert sorted(e["target"] for e in external) == [
        "http://example.org", "https://example.com/p", "https://example.net/r"]


def test_links_in_code_fences_spans_and_comments_are_ignored(tmp_path):
    root = _tree(tmp_path, {"a.md": "```md\n[x](missing1.md)\n```\n"
                                    "~~~~\n[y](missing2.md)\n```\nstill code\n~~~~\n"
                                    "`[z](missing3.md)` <!-- [c](missing4.md) -->\n"
                                    "[real](missing5.md)\n"})
    findings, _ = lc.check(root, ["a.md"])
    assert [f["target"] for f in findings] == ["missing5.md"]
    assert findings[0]["line"] == 10


def test_heading_slugs_follow_github(tmp_path):
    text = ("# Hello, World!\n## Hello, World!\n## `code` and *em* [link](x)\n"
            "Setext\n======\n<a name=\"custom\"></a>\n")
    assert {"hello-world", "hello-world-1", "code-and-em-link", "setext",
            "custom"} <= lc.anchors(text)


def test_the_cli_writes_json_lines_and_exits_1_on_findings(tmp_path):
    root = _tree(tmp_path / "t", {"a.md": "[x](nope.md)\n"})
    (tmp_path / "list.txt").write_text("a.md\n")
    out, ext = tmp_path / "f.jsonl", tmp_path / "e.jsonl"
    assert lc.main(["--root", str(root), "--out", str(out), "--external", str(ext),
                    "--files-from", str(tmp_path / "list.txt")]) == 1
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert rows == [{"file": "a.md", "line": 1, "target": "nope.md",
                     "reason": "no such file or folder"}]
    assert lc.main(["--root", str(root), "--out", str(out), "../escape.md"]) == 2


def test_link_check_is_stdlib_only():
    src = (DOCS / "link_check.py").read_text(encoding="utf-8")
    imports = re.findall(r"^(?:from|import) ([\w.]+)", src, re.M)
    mods = {m.split(".")[0] for m in imports}
    assert [m for m in imports if m.startswith("urllib")] == ["urllib.parse"]
    assert re.findall(r"^from urllib\.parse import (\w+)$", src, re.M) == ["unquote"]
    mods.discard("urllib")                       # urllib.parse.unquote only: no request
    assert mods <= set(sys.stdlib_module_names) | {"__future__"}, mods
    assert not mods & {"socket", "http", "urllib", "ssl", "subprocess"}, mods
    assert "urlopen" not in src


# ---- the lane's lint-only config ---------------------------------------------------------

def test_the_lint_lane_config_loads_and_holds_no_id_key_email_or_url(monkeypatch):
    from agentflow_loop import config

    path = DOCS / "lint-lane.toml"
    monkeypatch.setenv("AGENTFLOW_CONFIG", str(path))
    s = config.load()
    assert s.name == "mh-docs" and s.approvers == ("none",)
    assert str(s.workspace).replace("\\", "/").endswith("/tmp/mh-docs/work")
    assert ru.WORK_ROOT.as_posix() == "/tmp/mh-docs"
    import tomllib
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    assert set(raw) == {"install", "accounts", "approvers"}
    assert raw["accounts"]["claude"]["org_id"] == "none"
    assert raw["accounts"]["devin"]["team_id"] == "none"

    def values(node):
        if isinstance(node, dict):
            for v in node.values():
                yield from values(v)
        elif isinstance(node, list):
            for v in node:
                yield from values(v)
        else:
            yield str(node)

    for v in values(raw):
        assert "@" not in v and "://" not in v, v
        assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}|\d{6,}|[A-Za-z0-9_-]{32,}", v), v
        assert not re.search(r"(?i)key|token|secret|password", v), v


# ---- the worker: manifest checks ---------------------------------------------------------

BUCKET = "harness-results-tenant-x"
GCS = "https://storage.googleapis.com"
MURL = f"{GCS}/{BUCKET}/runs/u1/manifest.json?X-Goog-Signature=ab"
SURL = f"{GCS}/{BUCKET}/src/u1.tgz?X-Goog-Signature=cd"
RURL = f"{GCS}/{BUCKET}/runs/u1/results.tgz?X-Goog-Signature=ef"
LOCK = b"version = 1\n"
LOCK_SHA = hashlib.sha256(LOCK).hexdigest()

GOOD_DIRECTIVE = """# Demo: a docs change

**Size:** S.

## 1. Why this exists

A small docs fix.

## 2. Scope

<!-- scope: docs/GUIDE.md -->

1. `docs/GUIDE.md`: fix a sentence.

## Verification

```
uv run --frozen python -m pytest -q packages
```

## Forbidden Actions

- Nothing else.

## Required from User

- Nothing.

## 4. Completion criteria

- [ ] The guide reads well.

## 6. Report

Test counts.

<!-- queue:start -->
## Queue

| Field | Value |
|---|---|
| Status | {status} |
| Assigned to | devin |
{model}| Branch | - |
| Base branch | - |

**Status log**
- 2026-12-13 08:00 · test · none → {status} — created
<!-- queue:end -->
"""


def _directive(status="Draft", model="", verification=True) -> bytes:
    text = GOOD_DIRECTIVE.format(status=status,
                                 model=f"| Model | {model} |\n" if model else "")
    if not verification:
        text = re.sub(r"## Verification\n\n```\n.*?```\n", "", text, flags=re.S)
    return text.encode()


def _archive(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _source(**extra) -> dict[str, bytes]:
    files = {"uv.lock": LOCK,
             "docs/GUIDE.md": b"# Guide\n\n## Setup\n\nSee [the demo](directives/Demo_Directive.md)"
                              b" and [setup](#setup).\n",
             "docs/directives/Demo_Directive.md": _directive()}
    files.update(extra)
    return {k: v for k, v in files.items() if v is not None}


def _manifest(source: bytes, **over) -> dict:
    doc = {"schema": ru.lint.SCHEMA, "lane": "docs", "unit": "u1", "repo": "owner/demo",
           "sha": "a" * 40,
           "source": {"url": SURL, "sha256": hashlib.sha256(source).hexdigest(),
                      "bytes": len(source)},
           "results": {"url": RURL, "max_bytes": 1024 * 1024}}
    for key, value in over.items():
        if "." in key:
            outer, inner = key.split(".")
            doc[outer] = {**doc[outer], inner: value}
        else:
            doc[key] = value
    return doc


def _raw(doc) -> bytes:
    return json.dumps(doc).encode()


SRC = _archive(_source())


def test_a_good_manifest_with_and_without_changed_passes():
    assert "changed" not in ru.check_manifest(_raw(_manifest(SRC)), manifest_url=MURL)
    doc = ru.check_manifest(_raw(_manifest(SRC, changed=["docs/b.md", "docs/a.md"])),
                            manifest_url=MURL)
    assert doc["changed"] == ["docs/a.md", "docs/b.md"]


@pytest.mark.parametrize("over, why", [
    ({"lane": "lint"}, "another lane"),
    ({"command": "rm -rf /"}, "unknown"),          # the manifest never names a command
    ({"sha": "A" * 40}, "sha"),
    ({"source.url": f"{GCS}/{BUCKET}/runs/u1.tgz"}, "under src/"),
    ({"results.url": f"{GCS}/harness-results-other/runs/u1/r.tgz"}, "one harness-results"),
    ({"results.max_bytes": ru.lint.MAX_RESULTS_BYTES + 1}, "max_bytes"),
    ({"changed": "docs/a.md"}, "list"),
    ({"changed": ["../etc/passwd"]}, r"\.\."),
    ({"changed": ["/abs/a.md"]}, "charset"),
    ({"changed": ["docs//a.md"]}, "empty"),
    ({"changed": ["a\\b.md"]}, "charset"),
    ({"changed": [7]}, "charset"),
    ({"changed": ["a.md"] * (ru.MAX_CHANGED + 1)}, "at most"),
])
def test_bad_manifests_are_refused(over, why):
    with pytest.raises(ru.Refused, match=why):
        ru.check_manifest(_raw(_manifest(SRC, **over)), manifest_url=MURL)


def test_the_lint_lanes_checks_are_reused_not_copied():
    src = (DOCS / "run_unit.py").read_text(encoding="utf-8")
    for name in ("check_url", "fetch", "check_source", "extract", "upload", "scrub_files",
                 "check_manifest"):
        assert f"lint.{name}(" in src, name
        assert f"def {name}(" not in src or name == "check_manifest", name
    assert ru.lint.MAX_SOURCE_BYTES == 256 * 1024 * 1024       # not loosened
    assert ru.Refused is ru.lint.Refused


# ---- the worker end to end, against a fake opener ----------------------------------------

class _Resp:
    def __init__(self, data: bytes = b"", status: int = 200):
        self._buf, self.status = io.BytesIO(data), status

    def read(self, n=-1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeGCS:
    def __init__(self, objects: dict[str, bytes]):
        self.objects, self.puts = objects, {}

    def __call__(self, req, timeout=None):
        url = req.full_url
        if req.get_method() == "PUT":
            self.puts[url] = req.data
            return _Resp(status=200)
        if url not in self.objects:
            raise ru.urllib.error.URLError("not found")
        return _Resp(self.objects[url])


def _results(gcs: FakeGCS) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(gcs.puts[RURL]), mode="r:gz") as tf:
        return {m.name: tf.extractfile(m).read() for m in tf.getmembers() if m.isfile()}


def _run(tmp_path, files=None, lock=LOCK_SHA, **over):
    source = _archive(files if files is not None else _source())
    gcs = FakeGCS({MURL: _raw(_manifest(source, **over)), SURL: source})
    code, line = ru.run_unit(MURL, opener=gcs, workdir=tmp_path / "w", lock_sha256=lock)
    result = json.loads(_results(gcs)["result.json"]) if RURL in gcs.puts else None
    return code, line, result, gcs


@pytest.mark.parametrize("murl, objects", [
    ("http://storage.googleapis.com/harness-results-tenant-x/runs/u1/m.json", {}),
    (MURL, {}),
    (MURL, {MURL: _raw(_manifest(SRC, schema="nope"))}),
    (MURL, {MURL: _raw(_manifest(SRC, changed=["../x.md"]))}),
])
def test_a_bad_url_or_manifest_is_refused_before_anything_runs(murl, objects, tmp_path,
                                                                monkeypatch):
    monkeypatch.setattr(ru, "run_checks", lambda *a: pytest.fail("a check ran"))
    gcs = FakeGCS(objects)
    code, line = ru.run_unit(murl, opener=gcs, workdir=tmp_path / "w", lock_sha256=LOCK_SHA)
    assert code == 2 and gcs.puts == {} and line.startswith("run_unit: refused")
    assert "://" not in line and not (tmp_path / "w").exists()


@pytest.mark.parametrize("files", [_source(), _source(**{"uv.lock": None})])
def test_a_lock_mismatch_is_an_error_and_nothing_runs(files, tmp_path, monkeypatch):
    monkeypatch.setattr(ru, "run_checks", lambda *a: pytest.fail("a check ran"))
    code, line, result, _ = _run(tmp_path, files=files, lock="0" * 64)
    assert code == 0 and result["verdict"] == "error" and result["reason"] == "lock mismatch"
    assert "error: lock mismatch" in line


def test_an_image_without_a_baked_lock_hash_is_a_lock_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(ru, "run_checks", lambda *a: pytest.fail("a check ran"))
    monkeypatch.setattr(ru, "LOCK_SHA_FILE", tmp_path / "absent")
    source = _archive(_source())
    gcs = FakeGCS({MURL: _raw(_manifest(source)), SURL: source})
    code, line = ru.run_unit(MURL, opener=gcs, workdir=tmp_path / "w")
    assert code == 0 and "error: lock mismatch" in line


def test_the_baked_lock_hash_is_read_from_its_file(tmp_path):
    (tmp_path / "h").write_text(f"{LOCK_SHA}  uv.lock\n")
    assert ru.baked_lock_sha256(tmp_path / "h") == LOCK_SHA
    (tmp_path / "bad").write_text("not a hash\n")
    assert ru.baked_lock_sha256(tmp_path / "bad") is None


def test_a_clean_tree_passes(tmp_path):
    code, line, result, gcs = _run(tmp_path)
    assert code == 0, line
    assert result["verdict"] == "pass", result
    assert result["directive_lint"]["results"] == 1 and result["directive_lint"]["new_errors"] == 0
    assert result["links"]["files"] == 2 and result["links"]["broken"] == 0
    assert result["findings"] == 0 and "lane docs: pass" in line
    files = _results(gcs)
    manifest = json.loads(files["manifest.json"])
    for name, digest in manifest["files"].items():
        assert hashlib.sha256(files[name]).hexdigest() == digest
    assert {"result.json", "directive_lint.json", "links.jsonl", "console.log"} <= set(files)
    assert not (tmp_path / "w" / "work").exists()                # the tree is cleaned up


def test_a_broken_link_fails(tmp_path):
    files = _source(**{"README.md": b"[gone](docs/nope.md)\n"})
    code, line, result, gcs = _run(tmp_path, files=files)
    assert code == 0 and result["verdict"] == "fail" and result["links"]["broken"] == 1
    assert "fail, 1 findings" in line
    row = json.loads(_results(gcs)["links.jsonl"])
    assert row == {"file": "README.md", "line": 1, "target": "docs/nope.md",
                   "reason": "no such file or folder"}


def test_a_packed_tree_with_no_git_and_one_bad_directive_fails(tmp_path):
    files = _source(**{"docs/directives/Bad_Directive.md": _directive(verification=False)})
    code, line, result, gcs = _run(tmp_path, files=files)
    assert code == 0, line
    assert result["verdict"] == "fail", result
    assert result["directive_lint"]["results"] == 2 and result["directive_lint"]["new_errors"] >= 1
    report = json.loads(_results(gcs)["directive_lint.json"])
    assert any(f["path"] == "docs/directives/Bad_Directive.md" and f["level"] == "error"
               and f["new"] for f in report["findings"])


def test_a_tree_whose_directives_yield_no_lint_result_is_an_error(tmp_path):
    files = _source(**{"docs/directives/Demo_Directive.md": _directive(status="Done")})
    code, line, result, _ = _run(tmp_path, files=files)
    assert code == 0 and result["verdict"] == "error" and result["reason"] == "nothing linted"
    assert "error: nothing linted" in line and result["directive_lint"]["results"] == 0


def test_a_lint_step_that_reports_nothing_is_an_error_not_a_pass(tmp_path, monkeypatch):
    fake = ("import json, sys; out = sys.argv[sys.argv.index('--out') + 1]; "
            "json.dump({'results': 0, 'new_errors': 0, 'findings': []}, open(out, 'w'))")
    monkeypatch.setattr(ru, "lint_command", lambda root, repo, out, files: [
        sys.executable, "-c", fake, "--out", str(out)])
    code, _, result, _ = _run(tmp_path, changed=["docs/directives/Demo_Directive.md"])
    assert code == 0 and result["verdict"] == "error" and result["reason"] == "nothing linted"


def test_a_crashed_lint_step_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(ru, "lint_command",
                        lambda *a: [sys.executable, "-c", "raise SystemExit(3)"])
    code, _, result, _ = _run(tmp_path)
    assert code == 0 and result["verdict"] == "error" and "directive lint" in result["reason"]


def test_changed_limits_both_steps_to_the_files_it_names(tmp_path):
    files = _source(**{"docs/directives/Bad_Directive.md": _directive(verification=False),
                       "OLD.md": b"[gone](nope.md)\n"})
    code, _, result, _ = _run(tmp_path, files=files,
                              changed=["docs/GUIDE.md", "docs/directives/Demo_Directive.md",
                                       "docs/deleted.md", "pkg/a.py"])
    assert code == 0 and result["verdict"] == "pass", result
    assert result["changed"] == 4
    assert result["directive_lint"]["results"] == 1 and result["links"]["files"] == 2


def test_a_changed_list_with_no_directive_skips_lint_and_checks_links(tmp_path, monkeypatch):
    monkeypatch.setattr(ru, "lint_command", lambda *a: pytest.fail("lint ran"))
    code, _, result, _ = _run(tmp_path, changed=["docs/GUIDE.md"])
    assert code == 0 and result["verdict"] == "pass"
    assert result["directive_lint"] == {"skipped": "no changed directive"}


def test_an_unknown_model_without_a_catalog_is_an_offline_warning(tmp_path):
    files = _source(**{"docs/directives/Demo_Directive.md": _directive(model="swe-2-high")})
    code, _, result, gcs = _run(tmp_path, files=files)
    assert code == 0 and result["verdict"] == "pass", result
    assert result["directive_lint"]["offline"] == 1
    report = json.loads(_results(gcs)["directive_lint.json"])
    assert [f["level"] for f in report["findings"] if f["code"] == "model-row"] == ["warning"]


def test_the_baseline_in_the_tree_is_applied(tmp_path):
    # A warning recorded in docs/lint-baseline.json is not new; the result counts it.
    from agentflow_loop import directive_lint_baseline as lb

    probe = {"version": 1, "generated": "2026-12-13T00:00:00+00:00",
             "warnings": [lb.fingerprint("Demo_Directive.md", "criteria-tests",
                                         "completion criteria carry no <!-- test: <node id> "
                                         "--> tags — the review gate cannot existence-check "
                                         "a criterion's test")],
             "error_allowlist": []}
    files = _source(**{"docs/lint-baseline.json": json.dumps(probe).encode()})
    code, _, result, _ = _run(tmp_path, files=files)
    assert code == 0 and result["verdict"] == "pass"
    assert result["directive_lint"]["baselined"] == 1


def test_results_are_scrubbed_and_the_summary_holds_no_url(tmp_path):
    files = _source(**{"README.md": b"[x](token=ghp_" + b"A" * 30 + b".md)\n"})
    code, line, result, gcs = _run(tmp_path, files=files)
    assert code == 0 and result["verdict"] == "fail"
    out = _results(gcs)
    assert b"ghp_" not in out["links.jsonl"] and b"[REDACTED]" in out["links.jsonl"]
    assert result["scrubbed_files"] >= 1
    assert "://" not in line and "X-Goog" not in line


def test_an_archive_over_its_cap_is_not_uploaded(tmp_path):
    code, line, result, gcs = _run(tmp_path, **{"results.max_bytes": 1024})
    assert code == 1 and gcs.puts == {} and "larger than max_bytes" in line


def test_main_reads_the_manifest_url_and_lane_from_the_environment(monkeypatch, capsys):
    seen = {}

    def fake(url, *, lane, timeout_s, **kw):
        seen.update(url=url, lane=lane, timeout_s=timeout_s)
        return 2, "run_unit: refused: test"

    monkeypatch.setattr(ru, "run_unit", fake)
    monkeypatch.setenv("UNIT_MANIFEST_URL", MURL)
    monkeypatch.delenv("LANE", raising=False)
    monkeypatch.delenv("UNIT_TIMEOUT_SECONDS", raising=False)
    assert ru.main([]) == 2
    assert seen == {"url": MURL, "lane": "docs", "timeout_s": ru.DEFAULT_TIMEOUT_S}
    assert ru.DEFAULT_TIMEOUT_S < 5 * 60                     # inside max_minutes = 5
    assert "refused" in capsys.readouterr().err


def test_the_commands_are_fixed_in_the_worker():
    cmd = ru.lint_command(Path("/r"), "demo", Path("/o/l.json"), None)
    assert cmd[1:4] == [str(DOCS / "run_unit.py"), "--lint-directives", "--root"]
    link = ru.link_command(Path("/r/demo"), Path("/o"), Path("/l/md.txt"))
    assert link[1] == str(DOCS / "link_check.py") and "--files-from" in link
    env = ru._env(Path("/w"))
    assert env["AGENTFLOW_CONFIG"] == str(DOCS / "lint-lane.toml")
    assert not any(k.startswith(("GOOGLE", "UNIT_MANIFEST")) for k in env)


# ---- the image ---------------------------------------------------------------------------

def test_the_image_is_pinned_runs_as_non_root_and_bakes_in_nothing():
    df = (DOCS / "Dockerfile").read_text()
    froms = re.findall(r"^FROM\s+(\S+)", df, re.M)
    lint_from = re.findall(r"^FROM\s+(\S+)", (LINT / "Dockerfile").read_text(), re.M)
    assert froms == lint_from                                   # the M2 base, by digest
    assert re.search(r"@sha256:[0-9a-f]{64}$", froms[0])
    users = re.findall(r"^USER\s+(\S+)", df, re.M)
    assert users and users[-1].split(":")[0] not in ("0", "root")
    assert "--require-hashes" in df and "--no-deps" in df
    assert "uv sync --frozen --no-dev --no-install-workspace" in df
    assert "sha256sum uv.lock > /app/uv.lock.sha256" in df
    for line in re.findall(r"^(?:ENV|ARG)\b.*(?:\n\s+.*)*", df, re.M):
        assert not re.search(r"(?i)secret|token|password|credential|_key\b", line), line
    assert 'ENTRYPOINT ["python", "/app/run_unit.py"]' in df
    ignore = (DOCS / "Dockerfile.dockerignore").read_text().split("\n")
    assert [line for line in ignore if line and not line.startswith("#")][0] == "*"
    allowed = {line[1:] for line in ignore if line.startswith("!")}
    copied = {src for c in re.findall(r"^COPY\s+(.+)$", df, re.M) for src in c.split()[:-1]}
    assert copied == allowed
    for excluded in ("packages/vscode", "packages/*/tests_*"):
        assert excluded in ignore
    req = (DOCS / "requirements.txt").read_text()
    assert re.search(r"^uv==\d+\.\d+\.\d+ \\$", req, re.M)
    assert len(re.findall(r"--hash=sha256:[0-9a-f]{64}", req)) >= 2


def test_the_image_has_every_file_the_worker_loads():
    df = (DOCS / "Dockerfile").read_text()
    assert "COPY infra/mini-harness/lanes/lint/run_unit.py /app/lint_unit.py" in df
    for name in ("publish_step.py", "run_unit.py", "link_check.py", "lint-lane.toml"):
        assert re.search(rf"^COPY .*/{re.escape(name)}.* /app/$", df, re.M), name


def test_no_secret_billing_id_or_email_in_the_lane_files():
    for path in [*DOCS.iterdir(), MH_ROOT / "example.tfvars"]:
        if path.is_dir() or path.suffix == ".pyc":
            continue
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\b(?!0{6}-0{6}-0{6})[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}\b",
                             text), path
        for email in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", text):
            assert email.endswith("@example.com"), (path, email)
        assert "PRIVATE KEY" not in text and "ya29." not in text, path
        assert not re.search(r"gh[pousr]_[A-Za-z0-9]{16}|AIza[\w-]{30}", text), path


# ---- tfvars, cost and idle by default ----------------------------------------------------

def test_the_docs_lane_ships_disabled_and_secretless():
    lane = ce.read_tfvars(MH_ROOT / "example.tfvars")["lanes"]["docs"]
    assert lane == {"image": "harness-docs", "image_digest": "sha256:" + "0" * 64, "cpu": 1,
                    "memory": "2Gi", "max_minutes": 5, "max_parallel": 2,
                    "max_units_per_day": 20, "secrets": [], "enabled": False}
    assert set(lane) <= ce.LANE_KEYS


def test_the_example_tfvars_parses_as_hcl():
    hcl2 = pytest.importorskip("hcl2")
    with open(MH_ROOT / "example.tfvars", encoding="utf-8") as fh:
        lanes = hcl2.load(fh)["lanes"]
    assert lanes["docs"]["enabled"] is False and lanes["docs"]["max_minutes"] == 5


def test_the_estimator_prices_the_docs_lane_at_its_caps(capsys):
    prices = ce.load_prices(MH_ROOT / "prices.json", date(2026, 12, 12))
    tv = ce.read_tfvars(MH_ROOT / "example.tfvars")
    r = ce.estimate(tv, prices, g0_monthly_cap=10, ceiling=ce.owner_ceiling(APPROVAL))
    piece = {p["piece"]: p for p in r["pieces"]}["lane docs"]
    # 20 units x 31 days x 5 min x (1 vCPU x $0.00108 + 2 GiB x $0.00012) = $4.09
    assert piece["usd"] == 4.09 and "disabled, still counted" in piece["basis"]
    assert r["within_hard_stop"]
    assert ce.main([str(MH_ROOT / "example.tfvars"), "--g0-monthly-cap", "10",
                    "--today", "2026-12-12"]) == 0
    captured = capsys.readouterr()
    assert "lane docs" in captured.out and "idle by default" not in captured.err


def test_the_lane_adds_no_always_on_resource():
    assert ce.idle_findings() == []
    assert not list(DOCS.glob("*.tf"))           # the lane reuses modules/lane, adds no IaC


def test_env_keeps_git_away_from_the_unit_tree():
    env = ru._env(Path("/w"))
    assert env["GIT_DIR"] == "/nonexistent"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
