"""infra/modules + infra/mini-harness: the miniature harness on Google Cloud as code, M1
(docs/plans/2026-12-12-mini-harness-gcp-design.md sections 3, 3.1, 5 and 9).

Static checks of the OpenTofu files (no cloud, no provider download), the plan-time cost
estimator, and `tofu validate` when tofu (or terraform) is installed."""

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
INFRA = ROOT / "infra"
MODULES = INFRA / "modules"
G0_ROOT = INFRA / "harness" / "g0" / "iac"
MH_ROOT = INFRA / "mini-harness"
APPROVAL = INFRA / "harness" / "g0" / "approval.py"

spec = importlib.util.spec_from_file_location("mh_cost_estimate", MH_ROOT / "cost_estimate.py")
ce = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ce)

TODAY = date(2026, 12, 12)
PRICES = ce.load_prices(MH_ROOT / "prices.json", TODAY)

# Every resource the pilot root declared before M1 (git show aea4d3354:infra/harness/g0/iac).
OLD_ROOT_RESOURCES = {
    "google_artifact_registry_repository.runtime_images", "google_billing_budget.hard_cap",
    "google_cloudfunctions2_function.stop_billing", "google_project.pilot",
    "google_project_iam_member.budget_killer", "google_project_iam_member.runner_log_writer",
    "google_project_service.api", "google_pubsub_topic.budget_kill",
    "google_pubsub_topic_iam_member.billing_publisher", "google_service_account.budget_killer",
    "google_service_account.runner", "google_service_account.signer",
    "google_service_account_iam_member.owner_acts_as_runner",
    "google_service_account_iam_member.owner_tokens_as_signer",
    "google_storage_bucket.kill_switch_source", "google_storage_bucket.results",
    "google_storage_bucket_iam_member.signer_object_creator",
    "google_storage_bucket_iam_member.signer_object_viewer",
    "google_storage_bucket_object.kill_switch_source",
}


def _tf(folder: Path) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(folder.glob("*.tf")))


def _resources(folder: Path) -> set[str]:
    return {f"{t}.{n}" for t, n in
            re.findall(r'^resource "([a-z0-9_]+)" "([a-z0-9_]+)"', _tf(folder), re.M)}


def _variables(folder: Path) -> dict[str, bool]:
    """variable name -> has a default"""
    out = {}
    for m in re.finditer(r'^variable "([a-z0-9_]+)" \{\n(.*?)^\}', _tf(folder), re.M | re.S):
        out[m.group(1)] = bool(re.search(r"^\s+default\s*=", m.group(2), re.M))
    return out


def _module_args(folder: Path, name: str) -> dict[str, str]:
    m = re.search(rf'^module "{name}" \{{\n(.*?)^\}}', _tf(folder), re.M | re.S)
    assert m, f"module {name} not called in {folder}"
    return {k: v.strip() for k, v in re.findall(r"^\s+([a-z0-9_]+)\s*=\s*(.+?)\s*(?:#.*)?$",
                                                 m.group(1), re.M)}


def _estimate(tfvars: dict, g0=5.0):
    return ce.estimate(tfvars, PRICES, g0_monthly_cap=g0, ceiling=ce.owner_ceiling(APPROVAL))


def _piece(result, name):
    return next(p["usd"] for p in result["pieces"] if p["piece"] == name)


# ---- the cost estimator ------------------------------------------------------------------

def test_estimator_reproduces_the_design_worst_case():
    # Section 5: lint 10 x 31 x 10 min and summarizer 10 x 31 x 20 min at 1 vCPU / 2 GiB
    # = $4.09 + $8.18; Windows 1 run a day = 31 x 2 h x ~$0.273 + the 64 GiB image.
    tfvars = {"hard_stop_usd": 45, "alert_usd": 10, "windows_enabled": True,
              "windows_max_runs_per_day": 1,
              "lanes": {"lint": {"max_minutes": 10, "max_units_per_day": 10, "enabled": True},
                        "summarizer": {"max_minutes": 20, "max_units_per_day": 10}}}
    r = _estimate(tfvars, g0=5)
    assert _piece(r, "lane lint") == 4.09
    assert _piece(r, "lane summarizer") == 8.18  # disabled lanes still count
    assert _piece(r, "windows runs") == 16.94
    assert _piece(r, "windows image") == 3.2
    # 4.09 + 8.18 + 16.94 + 3.20 + 5 (G0) + 0.50 + 4.50 (lag margin, 10 percent of 45)
    assert r["worst_case_usd"] == pytest.approx(42.41, abs=0.02)
    assert r["within_hard_stop"]


def test_estimator_fails_closed_above_the_hard_stop(tmp_path):
    f = tmp_path / "t.tfvars"
    f.write_text('hard_stop_usd = 45\nalert_usd = 10\nwindows_enabled = true\n'
                 'windows_max_runs_per_day = 1\n'
                 'lanes = { big = { cpu = 2, memory_gib = 4, max_minutes = 60, '
                 'max_units_per_day = 24 } }\n')
    assert ce.main([str(f), "--g0-monthly-cap", "5", "--today", "2026-12-12"]) == 1


def test_estimator_assumes_the_owner_ceiling_for_g0_when_not_told():
    r = _estimate({"hard_stop_usd": 45, "alert_usd": 10}, g0=None)
    assert _piece(r, "g0 test runs") == ce.owner_ceiling(APPROVAL)
    assert "OWNER_MONTHLY_CEILING" in r["pieces"][0]["basis"]


@pytest.mark.parametrize("root", [G0_ROOT, MH_ROOT], ids=["pilot", "new-tenant"])
def test_example_tfvars_are_within_the_hard_stop(root, capsys):
    assert ce.main([str(root / "example.tfvars"), "--g0-monthly-cap", "10",
                    "--today", "2026-12-12"]) == 0
    assert "within the hard stop of 45" in capsys.readouterr().out


def test_estimator_refuses_a_stale_or_future_price_table(tmp_path, capsys):
    tv = str(MH_ROOT / "example.tfvars")
    assert ce.main([tv, "--g0-monthly-cap", "1", "--today", "2027-03-13"]) == 2
    assert "days old" in capsys.readouterr().err
    assert ce.main([tv, "--g0-monthly-cap", "1", "--today", "2026-12-11"]) == 2
    assert PRICES["max_age_days"] == 90


@pytest.mark.parametrize("body, msg", [
    ("hard_stop_usd = 45\nalert_usd = 45\n", "below"),
    ("hard_stop_usd = 45\nalert_usd = var.x\n", "not supported"),
    ("hard_stop_usd = 45\nhard_stop_usd = 40\nalert_usd = 1\n", "twice"),
    ("hard_stop_usd = \"50\"\nalert_usd = 1\n", "number"),
    ("hard_stop_usd = 45\nalert_usd = 1\nlanes = { a = { cpu = true } }\n", "number"),
    ("hard_stop_usd = 500\nalert_usd = 10\n", "owner's hard stop"),
    ("hard_stop_usd = 50\nalert_usd = 10\n", "owner's hard stop"),  # above the $45 kill
    ("hard_stop_usd = 45\nalert_usd = 1\nlanes = { a = { memroy = \"32Gi\" } }\n", "unknown"),
    ("hard_stop_usd = 45\nalert_usd = 1\nlanes = { a = { memory = \"32GB\" } }\n", "size"),
    ("hard_stop_usd = 45\nalert_usd = 1\nlanes = { a = { memory = \"2Gi\", memory_gib = 2 } }\n",
     "not both"),
    ("hard_stop_usd = 45\nalert_usd = 1\nlanes = { a = [\"x\"] }\n", "map of settings"),
    ("hard_stop_usd = 45\nalert_usd = 1\nlanes = { a = { cpu = 1, cpu = 2 } }\n", "twice"),
    ("hard_stop_usd = 45\nalert_usd = 1\nx = " + "[" * (sys.getrecursionlimit() + 100) + "\n",
     "nested too deeply"),
])
def test_estimator_rejects_bad_input(tmp_path, capsys, body, msg):
    f = tmp_path / "t.tfvars"
    f.write_text(body)
    assert ce.main([str(f), "--today", "2026-12-12"]) == 2
    assert msg in capsys.readouterr().err


def test_extra_var_files_match_exact_names_in_every_folder_but_not_the_priced_file(tmp_path,
                                                                                    monkeypatch):
    root, cwd, here = tmp_path / "root", tmp_path / "cwd", tmp_path / "here"
    for d in (root, cwd, here):
        d.mkdir()
    priced = root / "terraform.tfvars"                  # the file given is never reported
    for f in (priced, root / "a.auto.tfvars", root / "terraform.tfvars.bak",
              root / "b.auto.tfvars.orig", root / "notes.auto.tfvars.txt",
              cwd / "terraform.tfvars.json", cwd / "c.auto.tfvars.json",
              here / "d.auto.tfvars", here / "example.tfvars"):
        f.write_text("x = 1\n")
    (root / "e.auto.tfvars").mkdir()                    # a folder with the name is no file
    found = ce.extra_var_files(priced, [root, cwd, here, here])
    assert sorted(Path(f).name for f in found) == [
        "a.auto.tfvars", "c.auto.tfvars.json", "d.auto.tfvars", "terraform.tfvars.json"]
    assert found == sorted(found)                       # each once (here was given twice)
    monkeypatch.chdir(cwd)                              # the default folders include cwd
    assert str((cwd / "c.auto.tfvars.json").resolve()) in ce.extra_var_files(priced)


def test_the_estimator_notes_extra_var_files_from_the_current_folder(tmp_path, monkeypatch,
                                                                     capsys):
    (tmp_path / "terraform.tfvars").write_text("hard_stop_usd = 50\n")
    monkeypatch.chdir(tmp_path)
    assert ce.main([str(MH_ROOT / "example.tfvars"), "--g0-monthly-cap", "2",
                    "--today", "2026-12-12"]) == 0
    err = capsys.readouterr().err
    assert "terraform.tfvars" in err and "example.tfvars" not in err


def test_tfvars_reader_handles_the_subset_the_roots_use(tmp_path):
    f = tmp_path / "t.tfvars"
    f.write_text('# comment\nproject_id = "p-1" // trailing\n/* block\ncomment */\n'
                 'on = true\nnothing = null\nn = -1.5e1\nlist = ["a", "b",]\n'
                 'lanes = {\n  lint = {\n    cpu = 1\n    secrets = []\n  }\n'
                 '  "sum-mary" = { cpu = 2, enabled = false }\n}\n')
    assert ce.read_tfvars(f) == {
        "project_id": "p-1", "on": True, "nothing": None, "n": -15.0, "list": ["a", "b"],
        "lanes": {"lint": {"cpu": 1, "secrets": []}, "sum-mary": {"cpu": 2, "enabled": False}}}


def test_json_output_is_machine_readable(capsys):
    assert ce.main([str(MH_ROOT / "example.tfvars"), "--g0-monthly-cap", "3", "--json",
                    "--today", "2026-12-12"]) == 0
    out = json.loads(capsys.readouterr().out)
    # G0 3 + storage 0.50 + lag margin 4.50 + the example lanes: lint 4.09, summarizer 8.18
    # (M2) and docs 4.09 (L4, disabled, still counted)
    assert out["worst_case_usd"] == pytest.approx(24.37, abs=0.02)
    assert out["within_hard_stop"] is True


# ---- the budget stays tied to the owner's ceiling ----------------------------------------

def test_the_kill_switch_fires_below_the_owner_ceiling():
    # Owner, 2026-12-12: "Fire it at $45". The kill (hard_stop_usd) sits below the $50 monthly
    # ceiling (OWNER_MONTHLY_CEILING) so spend the budget has not seen yet still lands under it;
    # the $10 alert stays. Raising the kill to the ceiling or above is his decision.
    ceiling = ce.owner_ceiling(APPROVAL)
    assert ceiling == 50
    for root in (G0_ROOT, MH_ROOT):
        tv = ce.read_tfvars(root / "example.tfvars")
        default = re.search(r'variable "hard_stop_usd" \{.*?default\s*=\s*(\d+)', _tf(root), re.S)
        assert default and int(default.group(1)) == tv["hard_stop_usd"] == 45
        assert tv["hard_stop_usd"] < ceiling
        assert tv["alert_usd"] == 10 < tv["hard_stop_usd"]


def test_one_budget_whose_amount_is_the_hard_stop_and_alert_is_a_threshold():
    # compute_guard is left out: its budget stops opted-in VMs in a project that also runs
    # live services and never detaches billing (test_compute_guard.py, register row F-18).
    budgets = [r for folder in MODULES.iterdir() if folder.name != "compute_guard"
               for r in _resources(folder) if r.startswith("google_billing_budget.")]
    assert budgets == ["google_billing_budget.hard_cap"]
    budget = (MODULES / "tenant" / "budget.tf").read_text()
    assert "units         = tostring(var.hard_stop_usd)" in budget
    assert "var.alert_usd / var.hard_stop_usd" in budget
    assert "condition     = var.alert_usd < var.hard_stop_usd" in budget
    assert "pubsub_topic   = google_pubsub_topic.budget_kill.id" in budget


# ---- the module layout and the moves -----------------------------------------------------

def test_moved_blocks_cover_every_old_address_and_land_on_real_resources():
    moved = re.findall(r"moved \{\n\s+from = (\S+)\n\s+to\s+= (\S+)\n\}",
                       (G0_ROOT / "moved.tf").read_text())
    assert {f for f, _ in moved} == OLD_ROOT_RESOURCES
    targets = {"module.harness.module.tenant.": _resources(MODULES / "tenant"),
               "module.harness.module.store.": _resources(MODULES / "store"),
               "module.harness.": _resources(MODULES / "harness")}
    for _, to in moved:
        prefix = max((p for p in targets if to.startswith(p)), key=len)
        assert to[len(prefix):] in targets[prefix], to
    assert len({t for _, t in moved}) == len(moved)


def test_the_pilot_root_is_thin():
    assert _resources(G0_ROOT) == set()
    assert re.findall(r'^module "([a-z_]+)"', _tf(G0_ROOT), re.M) == ["harness"]


def test_both_roots_call_the_same_module_the_same_way():
    g0, mh = _module_args(G0_ROOT, "harness"), _module_args(MH_ROOT, "harness")
    assert g0.keys() == mh.keys()
    differ = {k for k in g0 if g0[k] != mh[k]}
    assert differ == {"source", "purpose_label", "create_state_bucket"}
    assert g0["create_state_bucket"] == "false"  # the pilot keeps local state
    assert set(_variables(G0_ROOT)) | {"create_state_bucket", "quota_project_id"} == set(
        _variables(MH_ROOT))


@pytest.mark.parametrize("caller, module", [
    (G0_ROOT, "harness"), (MH_ROOT, "harness"),
    (MODULES / "harness", "tenant"), (MODULES / "harness", "store")])
def test_module_calls_match_the_module_variables(caller, module):
    args = _module_args(caller, module)
    variables = _variables(MODULES / module)
    assert set(args) - {"source"} <= set(variables), set(args) - set(variables)
    required = {v for v, has_default in variables.items() if not has_default}
    assert required <= set(args), required - set(args)


def test_every_labelled_resource_carries_the_tenant_labels():
    harness = (MODULES / "harness" / "main.tf").read_text()
    for label in ('tenant  = var.tenant', 'harness = "agentflow"', 'stack   = "mini-harness"'):
        assert label in harness
    takes_labels = ("google_project", "google_storage_bucket", "google_pubsub_topic",
                    "google_cloudfunctions2_function", "google_artifact_registry_repository")
    for folder in ("tenant", "store", "harness"):
        for m in re.finditer(r'^resource "([a-z0-9_]+)" "[a-z0-9_]+" \{\n(.*?)^\}',
                             _tf(MODULES / folder), re.M | re.S):
            if m.group(1) in takes_labels:
                assert re.search(r"^\s+labels\s+=", m.group(2), re.M), m.group(0)[:80]


def test_stateful_resources_keep_prevent_destroy_and_billing_is_never_relinked():
    tenant = (MODULES / "tenant" / "main.tf").read_text()
    assert "ignore_changes  = [billing_account, org_id]" in tenant
    for folder, count in (("tenant", 1), ("store", 2)):
        assert _tf(MODULES / folder).count("prevent_destroy = true") == count
    assert 'name     = "harness-results-${var.project_id}"' in _tf(MODULES / "store")


def test_optional_apis_stay_off_by_default():
    for root in (G0_ROOT, MH_ROOT):
        v = _tf(root)
        for flag in ("secret_lanes_enabled", "windows_enabled"):
            assert re.search(rf'variable "{flag}" \{{.*?default\s*=\s*false', v, re.S), flag
    assert '"secretmanager.googleapis.com"' not in (MODULES / "tenant" / "main.tf").read_text()


def test_no_real_values_in_the_examples_and_no_state_committed():
    for root in (G0_ROOT, MH_ROOT):
        tv = ce.read_tfvars(root / "example.tfvars")
        assert tv["billing_account_id"] == "000000-000000-000000"
        assert tv["owner_member"].endswith("@example.com")
        assert "\n*.tfstate\n" in (root / ".gitignore").read_text()
    tracked = subprocess.run(["git", "-C", str(ROOT), "ls-files", "infra"], capture_output=True,
                             text=True).stdout.split()
    assert not [t for t in tracked if t.endswith((".tfstate", ".tfplan")) or "/.terraform/" in t]
    files = [p for d in (G0_ROOT, MH_ROOT, *MODULES.iterdir())
             for p in d.iterdir() if p.suffix in (".tf", ".tfvars", ".md", ".json")]
    for p in files:
        assert not re.search(r"\b(?!0{6}-0{6}-0{6})[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}\b",
                             p.read_text()), p


# ---- tofu fmt and validate, when a binary is installed -----------------------------------

TOFU = shutil.which("tofu") or shutil.which("terraform")


@pytest.mark.skipif(TOFU is None, reason="neither tofu nor terraform is installed")
@pytest.mark.parametrize("root", [G0_ROOT, MH_ROOT], ids=["pilot", "new-tenant"])
def test_tofu_fmt_and_validate(root, tmp_path):
    fmt = subprocess.run([TOFU, "fmt", "-check", "-recursive", str(INFRA)],
                         capture_output=True, text=True)
    assert fmt.returncode == 0, fmt.stdout + fmt.stderr
    copy = tmp_path / "infra"
    shutil.copytree(INFRA, copy, ignore=shutil.ignore_patterns(".terraform", "__pycache__"))
    work = copy / root.relative_to(INFRA)
    init = subprocess.run([TOFU, "init", "-backend=false", "-input=false"], cwd=work,
                          capture_output=True, text=True)
    if init.returncode != 0:
        pytest.skip(f"provider download failed, nothing validated: {init.stderr[-300:]}")
    val = subprocess.run([TOFU, "validate", "-no-color"], cwd=work, capture_output=True,
                         text=True)
    assert val.returncode == 0, val.stdout + val.stderr


def test_estimator_runs_as_a_script():
    out = subprocess.run([sys.executable, str(MH_ROOT / "cost_estimate.py"),
                          str(MH_ROOT / "example.tfvars"), "--g0-monthly-cap", "2",
                          "--today", "2026-12-12"], capture_output=True, text=True)
    assert out.returncode == 0 and "total" in out.stdout


def test_lane_memory_in_cloud_run_sizes_is_priced_not_dropped():
    base = {"hard_stop_usd": 45, "alert_usd": 10}
    big = _estimate({**base, "lanes": {"big": {"memory": "32Gi", "max_minutes": 60}}})
    gib = _estimate({**base, "lanes": {"big": {"memory_gib": 32, "max_minutes": 60}}})
    mib = _estimate({**base, "lanes": {"big": {"memory": "32768Mi", "max_minutes": 60}}})
    assert _piece(big, "lane big") == _piece(gib, "lane big") == _piece(mib, "lane big")
    # 10 x 31 x 60 min x (1 x 0.00108 + 32 x 0.00012) = 91.51
    assert _piece(big, "lane big") == 91.51
    assert big["within_hard_stop"] is False


@pytest.mark.parametrize("text", ['{"hard_stop_usd": Infinity, "alert_usd": 10}', '["x"]',
                                  '{"hard_stop_usd": NaN, "alert_usd": 1}'])
def test_json_tfvars_that_are_not_finite_or_not_an_object_are_refused(tmp_path, text):
    f = tmp_path / "t.tfvars.json"
    f.write_text(text)
    assert ce.main([str(f), "--today", "2026-12-12"]) == 2


def test_the_tenant_module_refuses_a_hard_stop_above_the_owners():
    v = (MODULES / "tenant" / "variables.tf").read_text()
    assert "var.hard_stop_usd <= 45" in v
    assert ce.OWNER_HARD_STOP_USD == 45
