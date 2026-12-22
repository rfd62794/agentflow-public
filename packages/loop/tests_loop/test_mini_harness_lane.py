"""infra/modules/lane + the lint lane worker: the miniature harness's M2
(docs/plans/2026-12-12-mini-harness-gcp-design.md sections 2.1, 3.2, 4, 5.1 and 9).

Static checks of the lane's OpenTofu files (no cloud, no provider download; the HCL parse
checks skip without python-hcl2), its image's Dockerfile, the plan-time estimator's lint
figure and the idle scan, and the worker's manifest checks run against a fake opener (no
network)."""

import hashlib
import http.client
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
INFRA = ROOT / "infra"
MODULES = INFRA / "modules"
LANE_MOD = MODULES / "lane"
HARNESS = MODULES / "harness"
MH_ROOT = INFRA / "mini-harness"
G0_ROOT = INFRA / "harness" / "g0" / "iac"
LINT = MH_ROOT / "lanes" / "lint"
APPROVAL = INFRA / "harness" / "g0" / "approval.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ce = _load("mh_cost_estimate_lane", MH_ROOT / "cost_estimate.py")
ru = _load("mh_lint_run_unit", LINT / "run_unit.py")


def _tf(folder: Path) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(folder.glob("*.tf")))


def _resources(folder: Path) -> set[str]:
    return {f"{t}.{n}" for t, n in
            re.findall(r'^resource "([a-z0-9_]+)" "([a-z0-9_]+)"', _tf(folder), re.M)}


def _block(text: str, header: str) -> str:
    m = re.search(rf"^{re.escape(header)} \{{\n(.*?)^\}}", text, re.M | re.S)
    assert m, header
    return m.group(1)


def _regexes(text: str) -> list[str]:
    """The regex() patterns in HCL text, unescaped once (HCL strings use \\ like JSON)."""
    return [json.loads(f'"{p}"') for p in re.findall(r'regex\("((?:[^"\\]|\\.)*)"', text)]


# ---- the lane module ---------------------------------------------------------------------

def test_every_new_tf_file_parses():
    hcl2 = pytest.importorskip("hcl2")
    for path in [*LANE_MOD.glob("*.tf"), *HARNESS.glob("*.tf"), MH_ROOT / "main.tf",
                 MH_ROOT / "variables.tf", MH_ROOT / "outputs.tf", G0_ROOT / "main.tf",
                 G0_ROOT / "variables.tf", G0_ROOT / "outputs.tf"]:
        with open(path, encoding="utf-8") as fh:
            hcl2.load(fh)
    with open(MH_ROOT / "example.tfvars", encoding="utf-8") as fh:
        assert set(hcl2.load(fh)["lanes"]) == {"lint", "docs", "summarizer"}


def test_the_lane_is_a_job_with_its_own_account_and_nothing_else():
    assert _resources(LANE_MOD) == {"google_service_account.lane",
                                    "google_service_account_iam_member.owner_acts_as_lane",
                                    "google_cloud_run_v2_job.lane"}
    text = _tf(LANE_MOD)
    # No service, no project role, no storage grant, no secret: signed URLs only (section 4).
    for word in ("google_cloud_run_v2_service", "google_project_iam", "google_storage_bucket_iam",
                 "secret_manager", "secretKeyRef", "value_source", "min_instance"):
        assert word not in text, word
    grant = _block(text, 'resource "google_service_account_iam_member" "owner_acts_as_lane"')
    assert "member             = var.owner_member" in grant
    assert 'role               = "roles/iam.serviceAccountUser"' in grant


def test_the_job_runs_one_task_once_within_its_timeout_and_may_be_replaced():
    job = _block(_tf(LANE_MOD), 'resource "google_cloud_run_v2_job" "lane"')
    for line in ("task_count  = 1", "parallelism = 1", "max_retries     = 0",
                 'timeout         = "${var.max_minutes * 60}s"',
                 "service_account = google_service_account.lane.email",
                 "deletion_protection = false", "image = var.image",
                 "cpu    = tostring(var.cpu)", "memory = var.memory",
                 'name     = "mh-${var.name}"'):
        assert line in job, line
    assert not re.search(r'name\s*=\s*"UNIT_MANIFEST_URL"', job)  # passed per execution only


def test_disabled_lanes_create_nothing_and_images_are_pinned():
    lanes = (HARNESS / "lanes.tf").read_text()
    assert "for_each = local.enabled_lanes" in lanes
    assert "enabled_lanes = { for name, lane in local.lanes : name => lane if lane.enabled }" in lanes
    assert "/${each.value.image}@${each.value.image_digest}\"" in lanes
    call = _block(lanes, 'module "lane"')
    args = set(re.findall(r"^\s+([a-z_]+)\s*=", call, re.M)) - {"source", "for_each"}
    variables = set(re.findall(r'^variable "([a-z_]+)"', _tf(LANE_MOD), re.M))
    assert args == variables


def _lanes_type() -> str:
    return _block((HARNESS / "variables.tf").read_text(), 'variable "lanes"')


def test_the_lanes_variable_and_the_estimator_agree():
    body = _lanes_type()
    keys = set(re.findall(r"^\s{4}([a-z_]+)\s+= optional\(", body, re.M))
    assert keys == ce.LANE_KEYS
    defaults = dict(re.findall(r"^\s{4}([a-z_]+)\s+= optional\([a-z]+, ([^)]+)\)", body, re.M))
    assert float(defaults["cpu"]) == ce.LANE_DEFAULTS["cpu"]
    assert float(defaults["max_minutes"]) == ce.LANE_DEFAULTS["max_minutes"]
    assert float(defaults["max_parallel"]) == ce.LANE_DEFAULTS["max_parallel"]
    assert float(defaults["max_units_per_day"]) == ce.LANE_DEFAULTS["max_units_per_day"]
    assert defaults["enabled"] == "false" and ce.LANE_DEFAULTS["enabled"] is False
    assert 'coalesce(lane.memory, "2Gi")' in (HARNESS / "lanes.tf").read_text()
    assert ce.LANE_DEFAULTS["memory"] == "2Gi"
    assert re.search(r"^\s+default = \{\}$", body, re.M)       # no lane unless given


def test_lane_names_digests_and_sizes_are_validated():
    harness, lane = _regexes(_lanes_type()), _regexes(_tf(LANE_MOD))
    name_rx = "^[a-z]([a-z0-9-]{0,20}[a-z0-9])?$"
    assert name_rx in harness and name_rx in lane
    for good in ("lint", "a", "summarizer", "py-lint-2", "a" * 22):
        assert re.match(name_rx, good), good
        assert 6 <= len(f"mh-lane-{good}") <= 30
    for bad in ("Lint", "a_b", "-x", "x-", "1x", "a" * 23, ""):
        assert not re.match(name_rx, bad), bad
    digest_rx = "^sha256:[0-9a-f]{64}$"
    assert digest_rx in harness
    assert re.match(digest_rx, "sha256:" + "ab" * 32)
    for bad in ("sha256:" + "AB" * 32, "latest", "sha256:abc", "sha512:" + "a" * 64):
        assert not re.match(digest_rx, bad)
    image_rx = "^[a-z0-9.-]+/[a-z0-9._/-]+@sha256:[0-9a-f]{64}$"
    assert image_rx in lane
    assert re.match(image_rx, "us-central1-docker.pkg.dev/p/harness-runtime/harness-py@sha256:"
                    + "0" * 64)
    assert not re.match(image_rx, "us-central1-docker.pkg.dev/p/r/harness-py:latest")
    mem_rx = "^[0-9]+(Mi|Gi)$"
    assert mem_rx in harness and mem_rx in lane
    assert re.match(mem_rx, "2Gi") and re.match(mem_rx, "512Mi")
    assert not re.match(mem_rx, "2GB") and not re.match(mem_rx, "1.5Gi")
    body = _lanes_type()
    for rule in ("contains([1, 2, 4, 8], lane.cpu)", "!lane.enabled || length(lane.secrets) == 0",
                 "!lane.enabled || lane.image_digest != null",
                 '"protectedapp", "protectedlists"',
                 "lane.max_minutes <= 1440", "lane.memory == null || lane.memory_gib == null"):
        assert rule in body, rule
    assert "contains([1, 2, 4, 8], var.cpu)" in _tf(LANE_MOD)


def test_both_roots_pass_lanes_and_run_none_by_default():
    for root in (G0_ROOT, MH_ROOT):
        assert re.search(r"^\s+lanes\s+= var\.lanes$", _tf(root), re.M)
        var = _block((root / "variables.tf").read_text(), 'variable "lanes"')
        assert re.search(r"^\s+default\s+= \{\}$", var, re.M)
        assert "module.harness.lane_jobs" in (root / "outputs.tf").read_text()
    assert "lanes" not in ce.read_tfvars(G0_ROOT / "example.tfvars")


def test_the_example_builds_only_the_secretless_lint_lane():
    lanes = ce.read_tfvars(MH_ROOT / "example.tfvars")["lanes"]
    assert lanes["lint"]["enabled"] is True and lanes["lint"]["secrets"] == []
    assert re.match(r"^sha256:0{64}$", lanes["lint"]["image_digest"])     # a placeholder
    assert lanes["summarizer"]["enabled"] is False and lanes["summarizer"]["secrets"]
    for lane in lanes.values():
        assert not lane.get("enabled") or not lane.get("secrets")


# ---- no secret, billing id, email or state in what M2 adds -------------------------------

M2_FILES = [*LANE_MOD.iterdir(), *LINT.iterdir(), HARNESS / "lanes.tf", MH_ROOT / "example.tfvars"]


def test_no_secret_billing_id_or_email_in_the_new_files():
    for path in M2_FILES:
        if path.suffix == ".pyc" or path.is_dir():
            continue
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\b(?!0{6}-0{6}-0{6})[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}\b",
                             text), path
        for email in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", text):
            assert email.endswith("@example.com"), (path, email)
        assert "PRIVATE KEY" not in text and "ya29." not in text, path
        assert not re.search(r"gh[pousr]_[A-Za-z0-9]{16}|AIza[\w-]{30}", text), path
    assert not any(p.suffix in (".tfstate", ".tfplan", ".key") for p in M2_FILES)


def test_the_image_is_pinned_runs_as_non_root_and_bakes_in_nothing():
    df = (LINT / "Dockerfile").read_text()
    froms = re.findall(r"^FROM\s+(\S+)", df, re.M)
    assert len(froms) == 1 and re.search(r":[0-9.]+-slim-bookworm@sha256:[0-9a-f]{64}$", froms[0])
    users = re.findall(r"^USER\s+(\S+)", df, re.M)
    assert users and users[-1].split(":")[0] not in ("0", "root")
    assert "--require-hashes" in df and "--no-deps" in df
    for line in re.findall(r"^(?:ENV|ARG)\b.*(?:\n\s+.*)*", df, re.M):
        assert not re.search(r"(?i)secret|token|password|credential|_key\b", line), line
    assert 'ENTRYPOINT ["python", "/app/run_unit.py"]' in df
    copies = re.findall(r"^COPY\s+(.+)$", df, re.M)
    ignore = (LINT / "Dockerfile.dockerignore").read_text().split("\n")
    assert [line for line in ignore if line and not line.startswith("#")][0] == "*"
    allowed = {line[1:] for line in ignore if line.startswith("!")}
    copied = {src for c in copies for src in c.split()[:-1]}
    assert copied == allowed
    req = (LINT / "requirements.txt").read_text()
    assert re.search(r"^ruff==\d+\.\d+\.\d+ \\$", req, re.M)
    assert len(re.findall(r"--hash=sha256:[0-9a-f]{64}", req)) >= 2


# ---- idle by default and the estimator ---------------------------------------------------

def test_the_lane_module_is_scanned_and_idles():
    scanned = {p.relative_to(ROOT).as_posix() for p in ce.iac_files()}
    assert "infra/modules/lane/main.tf" in scanned and "infra/modules/harness/lanes.tf" in scanned
    assert ce.idle_findings() == []
    for res in _resources(LANE_MOD):
        assert res.split(".")[0] in ce.KNOWN_IDLE_TYPES, res


def test_a_lane_with_a_minimum_count_would_be_refused(tmp_path):
    (tmp_path / "main.tf").write_text(
        'resource "google_cloud_run_v2_job" "x" {\n  template {\n    template {\n'
        '      scaling { min_instance_count = 1 }\n    }\n  }\n}\n')
    assert any("min_instance_count = 1" in f for f in ce.idle_findings([tmp_path]))


def test_the_estimator_prices_the_example_lint_lane(capsys):
    prices = ce.load_prices(MH_ROOT / "prices.json", date(2026, 12, 12))
    tv = ce.read_tfvars(MH_ROOT / "example.tfvars")
    r = ce.estimate(tv, prices, g0_monthly_cap=10, ceiling=ce.owner_ceiling(APPROVAL))
    pieces = {p["piece"]: p for p in r["pieces"]}
    # 10 units x 31 days x 10 min x (1 vCPU x $0.00108 + 2 GiB x $0.00012) = $4.09
    assert pieces["lane lint"]["usd"] == 4.09
    assert pieces["lane summarizer"]["usd"] == 8.18
    assert "disabled, still counted" in pieces["lane summarizer"]["basis"]
    assert pieces["lane docs"]["usd"] == 4.09                 # the docs lane (L4), disabled
    assert r["within_hard_stop"] and r["worst_case_usd"] == pytest.approx(31.37, abs=0.02)
    assert ce.main([str(MH_ROOT / "example.tfvars"), "--g0-monthly-cap", "10",
                    "--today", "2026-12-12"]) == 0
    assert "idle by default" not in capsys.readouterr().err


# ---- the worker: manifest checks ---------------------------------------------------------

BUCKET = "harness-results-tenant-x"
GCS = "https://storage.googleapis.com"
MURL = f"{GCS}/{BUCKET}/runs/u1/manifest.json?X-Goog-Signature=ab"
SURL = f"{GCS}/{BUCKET}/src/u1.tgz?X-Goog-Signature=cd"
RURL = f"{GCS}/{BUCKET}/runs/u1/results.tgz?X-Goog-Signature=ef"


def _archive(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


SOURCE = _archive({"pkg/a.py": b"import os\n", "pyproject.toml": b"[project]\nname='x'\n"})


def _manifest(**over) -> dict:
    doc = {"schema": ru.SCHEMA, "lane": "lint", "unit": "u1", "repo": "owner/repo",
           "sha": "a" * 40,
           "source": {"url": SURL, "sha256": hashlib.sha256(SOURCE).hexdigest(),
                      "bytes": len(SOURCE)},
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


@pytest.mark.parametrize("url, why", [
    ("http://storage.googleapis.com/harness-results-x/runs/m", "https"),
    ("ftp://storage.googleapis.com/harness-results-x/runs/m", "https"),
    ("file:///etc/passwd", "https"),
    ("https://evil.example/harness-results-x/runs/m", "not on"),
    ("https://harness-results-x.storage.googleapis.com/runs/m", "not on"),
    ("https://user:pw@storage.googleapis.com/harness-results-x/runs/m", "user"),
    ("https://storage.googleapis.com:8443/harness-results-x/runs/m", "port"),
    ("https://storage.googleapis.com/harness-results-x", "one object"),
    ("https://storage.googleapis.com/harness-results-x/../other/m", "one object"),
    ("https://storage.googleapis.com/harness-results-x/runs/m#frag", "fragment"),
    ("", "missing"), (None, "missing"), ("https://storage.googleapis.com/b/" + "x" * 9000, "long"),
])
def test_urls_must_be_https_signed_gcs_object_urls(url, why):
    with pytest.raises(ru.Refused, match=why):
        ru.check_url(url, "manifest")


def test_a_good_url_names_its_bucket_and_object():
    assert ru.check_url(MURL, "manifest") == (BUCKET, "runs/u1/manifest.json")


def test_a_good_manifest_passes():
    doc = ru.check_manifest(_raw(_manifest()), manifest_url=MURL)
    assert doc["unit"] == "u1"


@pytest.mark.parametrize("over, why", [
    ({"schema": "agentflow-mh-unit/2"}, "schema"),
    ({"lane": "summarizer"}, "another lane"),
    ({"command": "rm -rf /"}, "unknown"),          # the manifest never names a command
    ({"unit": "../u1"}, "unit"),
    ({"repo": "owner/repo; rm"}, "repo"),
    ({"sha": "A" * 40}, "sha"),
    ({"sha": "a" * 39}, "sha"),
    ({"source.sha256": "x" * 64}, "sha256"),
    ({"source.bytes": 0}, "bytes"),
    ({"source.bytes": ru.MAX_SOURCE_BYTES + 1}, "bytes"),
    ({"source.bytes": True}, "bytes"),
    ({"source.bytes": "10"}, "bytes"),
    ({"results.max_bytes": ru.MAX_RESULTS_BYTES + 1}, "max_bytes"),
    ({"source.url": "http://storage.googleapis.com/harness-results-tenant-x/src/u1.tgz"}, "https"),
    ({"results.url": f"{GCS}/harness-results-other/runs/u1/results.tgz"}, "one harness-results"),
    ({"source.url": f"{GCS}/{BUCKET}/runs/u1.tgz"}, "under src/"),
    ({"results.url": f"{GCS}/{BUCKET}/src/u1/results.tgz"}, "under runs/"),
])
def test_bad_manifests_are_refused(over, why):
    with pytest.raises(ru.Refused, match=why):
        ru.check_manifest(_raw(_manifest(**over)), manifest_url=MURL)


def test_a_manifest_missing_a_key_or_not_json_or_oversize_is_refused():
    doc = _manifest()
    del doc["results"]
    with pytest.raises(ru.Refused, match="missing"):
        ru.check_manifest(_raw(doc))
    with pytest.raises(ru.Refused, match="JSON"):
        ru.check_manifest(b"\xff{not json")
    with pytest.raises(ru.Refused, match="object"):
        ru.check_manifest(b"[1, 2]")
    with pytest.raises(ru.Refused, match="larger"):
        ru.check_manifest(b" " * (ru.MAX_MANIFEST_BYTES + 1))


def test_all_three_urls_must_share_one_results_bucket():
    other = f"{GCS}/harness-results-other/runs/u1/manifest.json"
    with pytest.raises(ru.Refused, match="one harness-results"):
        ru.check_manifest(_raw(_manifest()), manifest_url=other)
    plain = f"{GCS}/some-bucket"
    with pytest.raises(ru.Refused, match="one harness-results"):
        ru.check_manifest(_raw(_manifest(**{"source.url": f"{plain}/src/a",
                                            "results.url": f"{plain}/runs/a"})))


def test_the_source_must_be_its_exact_size_and_sha256():
    src = _manifest()["source"]
    assert ru.check_source(SOURCE, src) == src["sha256"]
    with pytest.raises(ru.Refused, match="size"):
        ru.check_source(SOURCE + b"x", src)
    flipped = SOURCE[:-1] + bytes([SOURCE[-1] ^ 1])
    with pytest.raises(ru.Refused, match="sha256"):
        ru.check_source(flipped, src)


def test_links_special_files_and_bombs_are_refused():
    link = tarfile.TarInfo("evil")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    with pytest.raises(ru.Refused, match="link"):
        ru.check_members([link])
    big = tarfile.TarInfo("big")
    big.size = ru.MAX_EXTRACTED_BYTES + 1
    with pytest.raises(ru.Refused, match="unpacks"):
        ru.check_members([big])
    with pytest.raises(ru.Refused, match="entries"):
        ru.check_members([tarfile.TarInfo(f"f{i}") for i in range(ru.MAX_MEMBERS + 1)])


def test_the_lint_command_is_fixed():
    cmd = ru.lint_command(Path("/o/ruff.json"))
    assert cmd[:2] == ["ruff", "check"] and "--no-cache" in cmd and cmd[-1] == "."
    assert ru.verdict(0, False) == "pass" and ru.verdict(1, False) == "fail"
    assert ru.verdict(2, False) == "error" and ru.verdict(None, True) == "timeout"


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


FAKE_LINT = ("import json, sys; out = sys.argv[1]; "
             "json.dump([{'code': 'F401', 'filename': 'pkg/a.py'}], open(out, 'w')); "
             "print('token=ghp_' + 'A' * 30); sys.exit(1)")


@pytest.fixture
def fake_lint(monkeypatch):
    monkeypatch.setattr(ru, "lint_command",
                        lambda out: [sys.executable, "-c", FAKE_LINT, str(out)])


def _results(gcs: FakeGCS) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(gcs.puts[RURL]), mode="r:gz") as tf:
        return {m.name: tf.extractfile(m).read() for m in tf.getmembers() if m.isfile()}


def test_a_unit_runs_and_its_result_goes_back_through_the_signed_url(fake_lint, tmp_path):
    gcs = FakeGCS({MURL: _raw(_manifest()), SURL: SOURCE})
    code, line = ru.run_unit(MURL, opener=gcs, workdir=tmp_path)
    assert code == 0, line
    assert list(gcs.puts) == [RURL]
    files = _results(gcs)
    result = json.loads(files["result.json"])
    assert result["schema"] == ru.RESULT_SCHEMA and result["verdict"] == "fail"
    assert result["findings"] == 1 and result["files"] == 2 and result["exit_code"] == 1
    assert result["sha"] == "a" * 40 and result["unit"] == "u1"
    assert result["manifest_sha256"] == hashlib.sha256(_raw(_manifest())).hexdigest()
    manifest = json.loads(files["manifest.json"])
    for name, digest in manifest["files"].items():
        assert hashlib.sha256(files[name]).hexdigest() == digest
    assert set(manifest["files"]) == {"result.json", "ruff.json", "console.log"}
    # Scrubbed before it leaves; the summary line holds no URL.
    assert b"ghp_" not in files["console.log"] and b"[REDACTED]" in files["console.log"]
    assert "https://" not in line and "X-Goog" not in line and "fail, 1 findings" in line


def test_a_source_that_does_not_match_is_an_error_result_and_lint_never_runs(tmp_path,
                                                                            monkeypatch):
    monkeypatch.setattr(ru, "run_lint", lambda *a: pytest.fail("lint ran on a bad source"))
    gcs = FakeGCS({MURL: _raw(_manifest(**{"source.sha256": "0" * 64})), SURL: SOURCE})
    code, _ = ru.run_unit(MURL, opener=gcs, workdir=tmp_path)
    assert code == 0
    result = json.loads(_results(gcs)["result.json"])
    assert result["verdict"] == "error" and "sha256" in result["reason"]


def test_an_oversize_source_download_is_cut_off(tmp_path, monkeypatch):
    monkeypatch.setattr(ru, "run_lint", lambda *a: pytest.fail("lint ran on a bad source"))
    gcs = FakeGCS({MURL: _raw(_manifest(**{"source.bytes": 10})), SURL: SOURCE})
    code, _ = ru.run_unit(MURL, opener=gcs, workdir=tmp_path)
    assert code == 0
    assert "larger than 10 bytes" in json.loads(_results(gcs)["result.json"])["reason"]


@pytest.mark.parametrize("murl, objects", [
    ("http://storage.googleapis.com/harness-results-tenant-x/runs/u1/m.json", {}),
    (MURL, {}),                                                        # cannot be fetched
    (MURL, {MURL: b"{" * (ru.MAX_MANIFEST_BYTES + 5)}),                 # oversize
    (MURL, {MURL: _raw(_manifest(schema="nope"))}),
])
def test_a_refused_manifest_writes_nothing_anywhere(murl, objects, tmp_path):
    gcs = FakeGCS(objects)
    code, line = ru.run_unit(murl, opener=gcs, workdir=tmp_path)
    assert code == 2 and gcs.puts == {} and line.startswith("run_unit: refused")
    assert "https://" not in line and "http://" not in line


def test_main_reads_the_manifest_url_from_the_environment(monkeypatch, capsys):
    seen = {}

    def fake(url, *, lane, timeout_s, **kw):
        seen.update(url=url, lane=lane, timeout_s=timeout_s)
        return 2, "run_unit: refused: test"

    monkeypatch.setattr(ru, "run_unit", fake)
    monkeypatch.setenv("UNIT_MANIFEST_URL", MURL)
    monkeypatch.setenv("LANE", "lint")
    monkeypatch.setenv("UNIT_TIMEOUT_SECONDS", "540")
    assert ru.main([]) == 2
    assert seen == {"url": MURL, "lane": "lint", "timeout_s": 540}
    assert "refused" in capsys.readouterr().err


# ---- review fixes: one-level image path, unparsable URLs, HTTP errors, lazy member count --

def _image_files() -> list[Path]:
    """The worker files the Dockerfile copies into /app (and the .dockerignore lets in)."""
    docker = (LINT / "Dockerfile").read_text(encoding="utf-8")
    ignore = (LINT / "Dockerfile.dockerignore").read_text(encoding="utf-8")
    copied = re.search(r"^COPY (.+) /app/$", docker, re.MULTILINE).group(1).split()
    assert all(f"!{c}" in ignore for c in copied)
    return [INFRA / c for c in copied]


def test_the_worker_loads_from_a_one_level_path_like_the_image():
    # In the image HERE is /app: it has one parent, so HERE.parents[2] would raise
    # IndexError at import. Run the source as if it sat in a one-level folder with no
    # publish_step.py beside it: the lookup must end in its own ImportError, not IndexError.
    src = (LINT / "run_unit.py").read_text(encoding="utf-8")
    fake = "/mh-lane-probe-not-a-real-folder/run_unit.py"
    assert len(Path(fake).resolve().parent.parents) == 1
    with pytest.raises(ImportError, match="publish_step.py not found"):
        exec(compile(src, fake, "exec"),  # noqa: S102 - our own file, run under a fake path
             {"__name__": "mh_probe", "__file__": fake})


def test_the_worker_runs_from_a_flat_folder_and_refuses_cleanly_with_no_input(tmp_path):
    files = _image_files()
    assert {f.name for f in files} == {"publish_step.py", "run_unit.py"}
    app = tmp_path / "app"
    app.mkdir()
    for f in files:
        shutil.copy2(f, app / f.name)
    proc = subprocess.run([sys.executable, "-I", "run_unit.py"], cwd=app, env={},
                          capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 2, proc.stderr
    assert "Traceback" not in proc.stderr and "run_unit: refused" in proc.stderr
    assert proc.stdout == ""


@pytest.mark.parametrize("url", ["https://[::1/harness-results-x/runs/m.json",
                                 "https://storage.googleapis.com]/b/o"])
def test_a_url_that_cannot_be_parsed_is_a_clean_refusal(url, tmp_path):
    with pytest.raises(ru.Refused, match="cannot be parsed"):
        ru.check_url(url, "manifest")
    gcs = FakeGCS({})
    code, line = ru.run_unit(url, opener=gcs, workdir=tmp_path)
    assert code == 2 and gcs.puts == {} and line.startswith("run_unit: refused")


class _BrokenResp(_Resp):
    def read(self, n=-1):
        raise http.client.IncompleteRead(b"")


def test_an_http_protocol_error_while_fetching_is_a_refusal():
    def opener(req, timeout=None):
        return _BrokenResp()

    with pytest.raises(ru.Refused, match="could not be fetched: IncompleteRead"):
        ru.fetch(MURL, 100, "manifest", opener)


def test_an_http_protocol_error_while_uploading_is_exit_1(fake_lint, tmp_path):
    gcs = FakeGCS({MURL: _raw(_manifest()), SURL: SOURCE})

    def opener(req, timeout=None):
        if req.get_method() == "PUT":
            raise http.client.BadStatusLine("garbage")
        return gcs(req, timeout)

    code, line = ru.run_unit(MURL, opener=opener, workdir=tmp_path)
    assert code == 1 and "upload failed: BadStatusLine" in line


def test_the_member_count_cap_fires_while_walking_the_archive(tmp_path, monkeypatch):
    monkeypatch.setattr(ru, "MAX_MEMBERS", 3)
    pulled = []

    def members():
        for i in range(10):
            pulled.append(i)
            yield tarfile.TarInfo(f"f{i}")

    with pytest.raises(ru.Refused, match="more than 3 entries"):
        ru.check_members(members())
    assert len(pulled) == 4  # stopped at the first member over the cap
    data = _archive({f"f{i}.py": b"x\n" for i in range(5)})
    with pytest.raises(ru.Refused, match="more than 3 entries"):
        ru.extract(data, tmp_path / "tree")
    assert not any((tmp_path / "tree").glob("*"))
    assert ru.extract(_archive({f"f{i}.py": b"x\n" for i in range(3)}), tmp_path / "ok") == 3


def test_the_unpacked_size_cap_stays_below_the_lane_memory():
    assert ru.MAX_EXTRACTED_BYTES <= 512 * 1024 * 1024 < 2 * 1024 ** 3
