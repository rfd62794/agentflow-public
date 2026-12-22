"""Provenance and JUnit XML helpers for cloud verify results (P2.1 / P2.4 iv)."""

from __future__ import annotations

import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from agentflow_loop import verify_cloud_lane
from agentflow_loop.verify_cloud_paths import SKIP_LIST_PATH, ids_sha, list_sha


def prepare_junit(seams, settings, repo_root, tier: str, cmd: str | None):
    """For a Linux cloud peer running `full` tier, append `--junitxml` pointing
    outside the verify worktree. Returns `(cmd, junit_path, cleanup)`."""
    plat = str(getattr(seams, "platform", None) or sys.platform)
    if not (verify_cloud_lane.serve_enabled(settings)
            and plat.startswith("linux") and tier == "full"):
        return cmd, None, lambda: None
    from agentflow_loop import verify, verify_suite
    base_cmd = cmd
    if not base_cmd:
        try:
            chosen, _ = verify_suite.suite_decision(repo_root, getattr(seams, "git", None))
            base_cmd = chosen if chosen.startswith(verify.DEFAULT_SUITE) else verify.DEFAULT_SUITE
        except Exception:                                                # noqa: BLE001
            base_cmd = verify.DEFAULT_SUITE
    tmp_dir = Path(tempfile.mkdtemp(prefix="agentflow-junit-"))
    junit_path = tmp_dir / "junit.xml"
    return (f"{base_cmd} --junitxml={junit_path.as_posix()}", junit_path,
            lambda: shutil.rmtree(tmp_dir, ignore_errors=True))


def _classname_to_file(classname: str, repo_root: Path | None) -> str:
    if not classname:
        return ""
    if classname.endswith(".py") or "/" in classname:
        return classname.replace("\\", "/")
    parts = classname.split(".")
    if repo_root is not None:
        root = Path(repo_root)
        for i in range(len(parts), 0, -1):
            cand = "/".join(parts[:i]) + ".py"
            if (root / cand).is_file():
                rest = parts[i:]
                return cand + ("::" + "::".join(rest) if rest else "")
    if len(parts) > 1 and parts[-1][:1].isupper():
        return "/".join(parts[:-1]) + ".py::" + parts[-1]
    return "/".join(parts) + ".py"


def _testcase_nodeid(tc, repo_root: Path | None) -> str:
    name = str(tc.attrib.get("name") or "").strip()
    classname = str(tc.attrib.get("classname") or "").strip()
    file_attr = str(tc.attrib.get("file") or "").strip().replace("\\", "/")
    if "::" in name and not classname:
        return name
    if file_attr:
        parts = classname.split(".") if classname else []
        mod_parts = file_attr.removesuffix(".py").split("/")
        cls_parts = parts[len(mod_parts):] if parts[:len(mod_parts)] == mod_parts else []
        return "::".join([file_attr, *cls_parts, name]) if name else file_attr
    prefix = _classname_to_file(classname, repo_root)
    return f"{prefix}::{name}" if prefix and name else (prefix or name)


def parse_junit(junit_path, repo_root=None) -> tuple[dict | None, str]:
    """Parse pytest `--junitxml` into `(counts_dict, skipped_ids_sha)`.
    Returns `(None, '')` when missing, unreadable, or malformed."""
    if not junit_path:
        return None, ""
    p = Path(junit_path)
    if not p.is_file():
        return None, ""
    try:
        root = ET.parse(str(p)).getroot()
    except Exception:                                                    # noqa: BLE001
        return None, ""
    suites = [root] if root.tag == "testsuite" else (
        root.findall("testsuite") if root.tag == "testsuites" else [])
    if not suites:
        return None, ""
    tests = failures = errors = skipped = 0
    skipped_ids: list[str] = []
    try:
        for ts in suites:
            tests += int(ts.attrib["tests"])
            failures += int(ts.attrib["failures"])
            errors += int(ts.attrib["errors"])
            skipped += int(ts.attrib["skipped"])
            for tc in ts.findall("testcase"):
                if tc.find("skipped") is not None:
                    nid = _testcase_nodeid(tc, repo_root)
                    if nid:
                        skipped_ids.append(nid)
    except (KeyError, ValueError, TypeError):
        return None, ""
    passed = tests - failures - errors - skipped
    if min(tests, failures, errors, skipped, passed) < 0:
        return None, ""
    return ({"passed": passed, "failed": failures, "error": errors,
             "skipped": skipped}, ids_sha(skipped_ids))


def read_skip_list_at(git, repo_root, sha: str) -> str | None:
    """Read `docs/verify/linux_platform_skips.txt` at `sha` via git."""
    if not sha or repo_root is None or git is None:
        return None
    try:
        code, out = git(repo_root, "show", f"{sha}:{SKIP_LIST_PATH}")
    except Exception:                                                    # noqa: BLE001
        return None
    return out if code == 0 and isinstance(out, str) and out.strip() else None


def provenance(seams, settings, repo_root, rep, *, junit_path=None) -> dict:
    """Additive provenance fields stamped onto `_run_request` result records."""
    plat = str(getattr(seams, "platform", None) or sys.platform)
    cloud_on = verify_cloud_lane.serve_enabled(settings) and plat.startswith("linux")
    base_sha = str(getattr(rep, "base_sha", "") or "")
    text = read_skip_list_at(getattr(seams, "git", None), repo_root, base_sha)
    out = {
        "platform": plat,
        "install_kind": "cloud" if cloud_on else "local",
        "base_sha": base_sha,
        "skip_list_sha": list_sha(text) if text else "",
    }
    if junit_path is not None:
        counts, s_sha = parse_junit(junit_path, repo_root)
        if counts is not None:
            out["junit_counts"] = counts
            out["skipped_ids_sha"] = s_sha
    return out
