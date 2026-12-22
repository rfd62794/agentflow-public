"""Idle by default, cheapest first (Robert, 2026-12-12 23:50Z; RULES.md, register F-19): the
rule is written where every agent reads it, and the mini-harness IaC check refuses anything
that would bill while nothing runs. Pure: reads files, never contacts Google Cloud."""

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
INFRA = ROOT / "infra"
MH_ROOT = INFRA / "mini-harness"
QUOTE = ("Yes Google cloud needs to be fully built to go idle when not being used. We want to "
         "be as cost-efficient as possible with everything. That needs to be a standing rule "
         "within the age of flow harness for all agents")

spec = importlib.util.spec_from_file_location("mh_cost_estimate_idle", MH_ROOT / "cost_estimate.py")
ce = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ce)


def _flat(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


# ---- the rule, where agents read it -------------------------------------------------------

def test_rules_md_carries_the_owner_rule_in_his_words():
    text = _flat(ROOT / "RULES.md")
    assert "## Idle by default, cheapest first" in text
    assert "Robert, 2026-12-12 23:50Z" in text and QUOTE in text
    for point in ("Cloud resources are idle by default", "scales to zero",
                  "spot/preemptible", "lifecycle",
                  "No standing resource without a recorded reason",
                  "Cheapest way that does the job, with everything", "F-19"):
        assert point in text, point


def test_the_rule_is_mirrored_and_registered_as_f19():
    for doc in ("AGENTS.md", "docs/COLLABORATION.md"):
        assert 'RULES.md`, "Idle by default, cheapest first"' in _flat(ROOT / doc), doc
    register = (ROOT / "docs/decisions/standing-grants-and-decisions-register.md").read_text(
        encoding="utf-8")
    row = next(line for line in register.splitlines() if line.startswith("| F-19 |"))
    assert QUOTE in row and "PR #1510" in row and "in force" in row
    assert len(re.findall(r"^\| F-19 \|", register, re.MULTILINE)) == 1
    design = _flat(ROOT / "docs/plans/2026-12-12-mini-harness-gcp-design.md")
    assert "### 5.1 Idle by default" in design and "agentflow-verify-1" in design


# ---- the IaC check ------------------------------------------------------------------------

def test_no_iac_in_the_repo_bills_while_idle():
    folders = sorted({p.parent for p in INFRA.rglob("*.tf")})
    assert MH_ROOT in folders and INFRA / "modules" / "tenant" in folders
    assert ce.idle_findings(folders) == []


def test_the_default_scan_walks_into_the_modules():
    scanned = {p.relative_to(ROOT).as_posix() for p in ce.iac_files()}
    every = {p.relative_to(ROOT).as_posix() for p in INFRA.rglob("*.tf")
             if ".terraform" not in p.parts}
    assert "infra/modules/tenant/main.tf" in scanned
    assert "infra/modules/harness/main.tf" in scanned and "infra/mini-harness/main.tf" in scanned
    assert "infra/harness/g0/iac/main.tf" in scanned
    assert every <= scanned                     # every .tf in infra/ that exists today
    assert ce.idle_findings() == []


def test_the_default_scan_reaches_nested_folders_and_json(tmp_path):
    (tmp_path / "modules" / "guard" / "function").mkdir(parents=True)
    (tmp_path / "modules" / "guard" / "function" / "main.py").write_text("x = {\n")
    (tmp_path / "modules" / "guard" / "main.tf").write_text(
        'resource "google_sql_database_instance" "db" {\n}\n')
    (tmp_path / "modules" / "guard" / "extra.tf.json").write_text('{"resource": {}}')
    found = ce.idle_findings([tmp_path])
    assert len(found) == 2, found
    assert any("google_sql_database_instance.db: bills while idle" in f for f in found)
    assert any("extra.tf.json: JSON IaC is not read" in f for f in found)


GOOD_VM = '''
resource "google_compute_instance_template" "win" {
  name = "mh-windows"
  scheduling {
    provisioning_model          = "SPOT"
    instance_termination_action = "DELETE"
    max_run_duration {
      seconds = 7200
    }
  }
}
'''


@pytest.mark.parametrize("tf, why", [
    (('resource "google_cloud_run_v2_service" "s" {\n  template {\n    scaling {\n'
      '      min_instance_count = 1\n    }\n  }\n}\n'), "min_instance_count = 1"),
    ('resource "google_cloud_run_v2_service" "s" {\n  scaling { min_instance_count = var.n }\n}\n',
     "min_instance_count = var.n"),
    (('resource "google_cloud_run_service" "s" {\n  metadata {\n    annotations = {\n'
      '      "autoscaling.knative.dev/minScale" = "2"\n    }\n  }\n}\n'), "minScale 2"),
    ('module "lane" {\n  source        = "./lane"\n  min_instances = 1\n}\n', "min_instances"),
    ('resource "google_compute_instance" "vm" {\n  machine_type = "e2-standard-8"\n}\n',
     'provisioning_model = "SPOT", instance_termination_action, max_run_duration'),
    (GOOD_VM.replace("    max_run_duration {\n      seconds = 7200\n    }\n", ""),
     "a VM without max_run_duration"),
    ('resource "google_sql_database_instance" "db" {\n  name = "x"\n}\n', "bills while idle"),
    ('resource "google_compute_router_nat" "nat" {\n  # idle-exempt: none\n}\n',
     "bills while idle"),
    ('  resource "google_sql_database_instance" "db" {\n    name = "x"\n  }\n',
     "google_sql_database_instance.db: bills while idle"),
    (('resource "google_compute_instance" "vm" {\n'
      '  labels = { note = "provisioning_model = \\"SPOT\\" max_run_duration {" }\n'
      '  scheduling {\n    instance_termination_action = "STOP"\n  }\n}\n'),
     'a VM without provisioning_model = "SPOT", max_run_duration'),
    (GOOD_VM.replace("    max_run_duration {\n      seconds = 7200\n    }\n",
                     '    description = "max_run_duration { seconds = 1 }"\n'),
     "a VM without max_run_duration"),
])
def test_the_check_finds_what_bills_while_idle(tmp_path, tf, why):
    (tmp_path / "main.tf").write_text(tf)
    found = ce.idle_findings([tmp_path])
    assert len(found) == 1 and why in found[0], found


@pytest.mark.parametrize("tf", [
    GOOD_VM,
    ('resource "google_cloud_run_v2_job" "j" {\n  template {\n    min_instance_count = 0\n'
     '    # min_instance_count = 3 in a comment does not count\n  }\n}\n'),
    ('resource "google_compute_address" "ip" {\n  # idle-exempt: F-19 a register row allows it\n'
     '  name = "x"\n}\n'),
    ('resource "google_storage_bucket" "b" {\n  name = "${var.a == "x" ? "{" : "}}"}-b"\n'
     '  labels = { k = "$${not an interpolation" }\n}\n'),
    ('resource "google_cloud_run_v2_service" "s" {\n  template {\n    scaling {\n'
     '      min_instance_count = "0"\n    }\n  }\n}\n'),
    ('resource "google_compute_instance" "vm" {\n  metadata_startup_script = <<-EOT\n'
     '    echo "{ unbalanced in a heredoc\n  EOT\n  scheduling {\n'
     '    provisioning_model = "SPOT"\n    instance_termination_action = "STOP"\n'
     '    max_run_duration {\n      seconds = 600\n    }\n  }\n}\n'),
    'data "google_compute_instance" "seen" {\n  name = "agentflow-verify-1"\n}\n',
    ('resource "google_storage_bucket" "b" {\n  name = "x { not a brace }"\n}\n'
     'resource "google_compute_network" "n" {\n  name = "n"\n}\n'),
])
def test_the_check_passes_idle_by_default_iac(tmp_path, tf):
    (tmp_path / "main.tf").write_text(tf)
    assert ce.idle_findings([tmp_path]) == []


def _block(typ: str, body: str = '  name = "x"\n', name: str = "r") -> str:
    return f'resource "{typ}" "{name}" {{\n{body}}}\n'


SPOT_SCHEDULING = GOOD_VM[GOOD_VM.index("  scheduling {"):GOOD_VM.rindex("}")]
MANUAL_RUN = ('  scaling {\n    scaling_mode = "MANUAL"\n    manual_instance_count = {n}\n  }\n'
              '  template {\n    containers {\n      image = "x"\n    }\n  }\n')


@pytest.mark.parametrize("typ", sorted(ce.VM_TYPES))
def test_every_way_to_declare_a_vm_gets_the_vm_checks(tmp_path, typ):
    (tmp_path / "main.tf").write_text(_block(typ, '  machine_type = "e2-standard-4"\n'))
    found = ce.idle_findings([tmp_path])
    assert len(found) == 1 and f"{typ}.r: a VM without" in found[0], found
    (tmp_path / "main.tf").write_text(_block(typ, SPOT_SCHEDULING))
    assert ce.idle_findings([tmp_path]) == []


@pytest.mark.parametrize("typ", [
    "google_compute_global_address", "google_cloud_run_v2_worker_pool",
    "google_app_engine_flexible_app_version", "google_spanner_instance",
    "google_bigtable_instance", "google_memcache_instance", "google_redis_cluster",
    "google_redis_instance", "google_dataproc_cluster", "google_composer_environment",
    "google_filestore_instance", "google_compute_disk"])
def test_always_on_types_are_refused(tmp_path, typ):
    assert typ in ce.ALWAYS_ON_TYPES
    (tmp_path / "main.tf").write_text(_block(typ))
    found = ce.idle_findings([tmp_path])
    assert len(found) == 1 and f"{typ}.r: bills while idle" in found[0], found


@pytest.mark.parametrize("tf, why", [
    (_block("google_cloud_run_v2_service", MANUAL_RUN.replace("{n}", "3")),
     "manual_instance_count = 3 (must be 0)"),
    (_block("google_cloud_run_v2_service", '  scaling {\n    scaling_mode = "MANUAL"\n  }\n'),
     'scaling_mode = "MANUAL" without manual_instance_count = 0'),
    (_block("google_compute_instance_group_manager", "  target_size = 2\n"),
     "managed instance group keeps VMs running unless target_size = 0"),
    (_block("google_compute_region_instance_group_manager", "  target_size = var.size\n"),
     "managed instance group"),
    (_block("google_compute_instance_group_manager"), "managed instance group"),
    (_block("google_compute_autoscaler", "  autoscaling_policy {\n    min_replicas = 1\n"
                                         "    max_replicas = 3\n  }\n"),
     "min_replicas = 1 (must be 0)"),
    ('module "vm" {\n  source = "terraform-google-modules/vm/google"\n}\n',
     'module source "terraform-google-modules/vm/google" is not a local'),
    ('module "vm" {\n  source = "git::https://example.com/vm.git"\n}\n', "is not a local"),
    ('module "vm" {\n  source = local.where\n}\n', "is not a local"),
    ('module "vm" {\n  count = 1\n}\n', "module source (none) is not a local"),
    ('module "vm" {\n  source = "../elsewhere"\n}\n', "outside the folders scanned"),
    (_block("google_compute_image"), "google_compute_image is not known to idle"),
    (_block("google_compute_instance_group"), "google_compute_instance_group is not known"),
    (_block("aws_instance"), "aws_instance is from a provider not known to idle"),
])
def test_the_scan_refuses_what_it_does_not_know_to_idle(tmp_path, tf, why):
    (tmp_path / "main.tf").write_text(tf)
    found = ce.idle_findings([tmp_path])
    assert len(found) == 1 and why in found[0], found


# Every resource type the harness IaC uses today, PR #1510's compute guard and cost guard
# included: each is known to idle.
HARNESS_TYPES = (
    "google_project", "google_project_service", "google_pubsub_topic",
    "google_pubsub_topic_iam_member", "google_billing_budget", "google_service_account",
    "google_service_account_iam_member", "google_project_iam_custom_role",
    "google_project_iam_member", "google_storage_bucket", "google_storage_bucket_object",
    "google_storage_bucket_iam_member", "google_cloudfunctions2_function",
    "google_cloud_run_v2_service_iam_member", "google_artifact_registry_repository")


@pytest.mark.parametrize("tf", [
    "".join(_block(t, name=f"r{i}") for i, t in enumerate(HARNESS_TYPES)),
    _block("google_compute_instance_group_manager", "  target_size = 0\n"),
    _block("google_cloud_run_v2_service", MANUAL_RUN.replace("{n}", "0")),
    _block("random_id") + _block("null_resource") + _block("terraform_data"),
    'module "lane" {\n  source = "./lane"\n}\n',
    ('data "archive_file" "src" {\n  type = "zip"\n}\n'
     'data "google_project" "p" {\n}\n'),
])
def test_the_scan_passes_what_is_known_to_idle(tmp_path, tf):
    (tmp_path / "main.tf").write_text(tf)
    assert ce.idle_findings([tmp_path]) == []


HEREDOC_THEN_EXEMPT = (
    'resource "google_compute_instance" "vm" {\n'
    '  machine_type = "e2-standard-8"\n'
    '  metadata_startup_script = <<EOT\n'
    'echo "one quote and a } brace\n'
    'EOT\n'
    '}\n'
    '    resource "google_compute_address" "ip" {\n'
    '      # idle-exempt: F-19 allowed by its row\n'
    '    }\n')


def test_a_heredoc_is_a_string_and_a_vm_after_it_is_still_checked(tmp_path):
    (tmp_path / "main.tf").write_text(HEREDOC_THEN_EXEMPT)
    found = ce.idle_findings([tmp_path])
    assert len(found) == 1 and "google_compute_instance.vm: a VM without" in found[0], found
    blocks = ce.tf_blocks(HEREDOC_THEN_EXEMPT)
    assert [(b["type"], b["name"]) for b in blocks] == [
        ("google_compute_instance", "vm"), ("google_compute_address", "ip")]


@pytest.mark.parametrize("tf, why", [
    ('resource "google_compute_network" "n" {\n  name = "n"\n', "unbalanced braces"),
    ('resource "google_compute_network" "n" {\n}\n}\n', "unbalanced braces"),
    ('resource "google_compute_network" "n" {\n  name = "n\n}\n', "string is not closed"),
    ('resource "google_compute_instance" "vm" {\n  s = <<-EOT\n    echo\n}\n',
     "heredoc <<-EOT is not closed"),
    ('resource "google_compute_network" "n" {\n  /* never closed\n}\n', "comment is not closed"),
    ('resource "google_compute_network" {\n}\n', "has one label"),
])
def test_what_the_check_cannot_read_is_a_finding(tmp_path, tf, why):
    (tmp_path / "main.tf").write_text(tf)
    found = ce.idle_findings([tmp_path])
    assert len(found) == 1 and "fail closed" in found[0] and why in found[0], found


def test_an_exemption_must_name_a_real_register_row(tmp_path):
    (tmp_path / "main.tf").write_text(
        'resource "google_compute_address" "ip" {\n  # idle-exempt: F-99 the owner keeps one IP\n'
        '  name = "x"\n}\n')
    found = ce.idle_findings([tmp_path])
    assert len(found) == 2, found
    assert "idle-exempt refused: F-99 is not a row of the register" in found[0]
    assert "google_compute_address.ip: bills while idle" in found[1]
    # A string that only looks like the comment is no exemption.
    (tmp_path / "main.tf").write_text(
        'resource "google_compute_address" "ip" {\n  name = "# idle-exempt: F-19 no"\n}\n')
    assert len(ce.idle_findings([tmp_path])) == 1


def test_no_exemption_is_accepted_when_the_register_cannot_be_read(tmp_path):
    (tmp_path / "main.tf").write_text(
        'resource "google_compute_address" "ip" {\n  # idle-exempt: F-19 a real row\n}\n')
    assert ce.idle_findings([tmp_path]) == []
    found = ce.idle_findings([tmp_path], register=tmp_path / "missing.md")
    assert len(found) == 2 and "the register cannot be read" in found[0], found
    assert ce.register_rows() >= {"F-17", "F-19"}


def test_a_missing_folder_to_scan_is_a_finding(tmp_path):
    found = ce.idle_findings([tmp_path / "nope"])
    assert len(found) == 1 and "no such folder" in found[0]


def test_blocks_are_split_at_their_own_braces():
    blocks = ce.tf_blocks('resource "a_b" "x" {\n  s = "}"\n  n { m = 1 }\n}\n'
                          '# resource "c_d" "y" {\nmodule "m" {\n}\n')
    assert [(b["type"], b["name"]) for b in blocks] == [("a_b", "x"), ("module", "m")]
    assert blocks[0]["raw"].endswith("m = 1 }\n}")


# ---- the estimator ------------------------------------------------------------------------

def test_the_estimator_refuses_iac_that_bills_while_idle(tmp_path, capsys):
    (tmp_path / "main.tf").write_text('resource "google_redis_instance" "r" {\n}\n')
    args = [str(MH_ROOT / "example.tfvars"), "--g0-monthly-cap", "2", "--today", "2026-12-12"]
    assert ce.main(args) == 0
    assert "always-on (idle)" in capsys.readouterr().out
    assert ce.main(args + ["--iac-dir", str(tmp_path)]) == 1
    assert "google_redis_instance.r: bills while idle" in capsys.readouterr().err
    (tmp_path / "main.tf").write_text('resource "google_compute_network" "n" {\n')
    assert ce.main(args + ["--iac-dir", str(tmp_path)]) == 1
    assert "unbalanced braces" in capsys.readouterr().err


def test_a_machine_left_on_is_priced_all_month_and_flagged(capsys):
    args = [str(MH_ROOT / "example.tfvars"), "--g0-monthly-cap", "2", "--today", "2026-12-12",
            "--always-on", "verify-vm=0.268", "--json"]
    assert ce.main(args) == 1                       # 0.268 x 24 x 31 = 199.39, above $45
    import json
    out = json.loads(capsys.readouterr().out)
    piece = next(p for p in out["pieces"] if p["piece"] == "always-on verify-vm")
    assert piece["usd"] == pytest.approx(0.268 * 24 * 31, abs=0.01)
    assert out["always_on"] == ["verify-vm"] and out["idle_findings"] == []
    with pytest.raises(ce.InputError):
        ce.parse_always_on(["no-price"])
