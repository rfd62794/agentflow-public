"""infra/modules/compute_guard + infra/cost-guard: a $45 budget whose notifications stop only
opted-in (cost-guard=stop) Compute Engine instances, never a never-stop name (bcl-*), never
billing (register row F-18; the budget counts the whole account by default, row F-20).

Static checks of the OpenTofu files (no cloud, no provider download), the guard function's
pure decision logic (no Google libraries), and `tofu validate` when tofu is installed."""

import ast
import base64
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
INFRA = ROOT / "infra"
MODULE = INFRA / "modules" / "compute_guard"
GUARD_ROOT = INFRA / "cost-guard"
FUNCTION = MODULE / "function" / "main.py"

spec = importlib.util.spec_from_file_location("compute_guard_main", FUNCTION)
cg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cg)

TF_FILES = sorted([*MODULE.glob("*.tf"), *GUARD_ROOT.glob("*.tf")])
ALL_FILES = [*TF_FILES, GUARD_ROOT / "example.tfvars", GUARD_ROOT / "README.md",
             FUNCTION, MODULE / "function" / "requirements.txt"]


def _tf(folder: Path) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(folder.glob("*.tf")))


def _variable(folder: Path, name: str) -> str:
    m = re.search(rf'^variable "{name}" \{{\n(.*?)^\}}', _tf(folder), re.M | re.S)
    assert m, f"variable {name} missing in {folder}"
    return m.group(1)


# ---- the OpenTofu files ------------------------------------------------------------------

@pytest.mark.parametrize("path", [*TF_FILES, GUARD_ROOT / "example.tfvars"],
                         ids=lambda p: str(p.relative_to(INFRA)))
def test_every_file_parses_as_hcl(path):
    hcl2 = pytest.importorskip("hcl2", reason="python-hcl2 is not installed")
    with path.open(encoding="utf-8") as f:
        assert hcl2.load(f)


def test_budget_defaults_to_45_and_is_capped_at_the_owners_45():
    for folder in (MODULE, GUARD_ROOT):
        assert re.search(r"^\s+default\s*=\s*45$", _variable(folder, "budget_usd"), re.M)
        assert re.search(r"^\s+default\s*=\s*10$", _variable(folder, "alert_usd"), re.M)
    v = _variable(MODULE, "budget_usd")
    assert "var.budget_usd > 0" in v and "var.budget_usd <= 45" in v
    assert "var.budget_usd == floor(var.budget_usd)" in v
    main = (MODULE / "main.tf").read_text()
    assert "condition     = var.alert_usd < var.budget_usd" in main
    assert "units         = tostring(var.budget_usd)" in main
    assert "var.alert_usd / var.budget_usd" in main


def test_never_stop_defaults_protect_the_game():
    # The variable only adds patterns (default []); the module always passes the defaults.
    for folder in (MODULE, GUARD_ROOT):
        v = _variable(folder, "never_stop_patterns")
        assert re.search(r"^\s+default\s*=\s*\[\]$", v, re.M), folder
        assert "add to" in v, folder
    main = (MODULE / "main.tf").read_text()
    assert re.search(r'^\s+default_never_stop = \["bcl-\*", "\*emberhold\*"\]$', main, re.M)
    assert ("never_stop         = distinct(concat(local.default_never_stop, "
            "var.never_stop_patterns))") in main
    assert 'NEVER_STOP       = join(",", local.never_stop)' in main
    assert "var.never_stop_patterns)" not in main.replace(
        "concat(local.default_never_stop, var.never_stop_patterns))", "")
    assert set(cg.DEFAULT_NEVER_STOP) == {"bcl-*", "*emberhold*"}
    assert 'default     = "cost-guard"' in _variable(MODULE, "label_key")
    assert 'default     = "stop"' in _variable(MODULE, "label_value")


def test_guarded_projects_is_required_and_non_empty():
    v = _variable(MODULE, "guarded_projects")
    assert "default" not in v
    assert "length(var.guarded_projects) > 0" in v


def _budget_filter(main: str) -> str:
    m = re.search(r"^  budget_filter \{\n(.*?)^  \}", main, re.M | re.S)
    assert m, "budget_filter missing"
    return m.group(1)


def _projects_filter(scope: str, guarded=("proj-a", "proj-b")):
    """What budget_filter.projects evaluates to for a scope, read from the module text:
    the conditional's account branch must be a bare null (no filter: the whole billing
    account) and its projects branch the guarded projects' numbers."""
    line = re.search(r"^\s+projects\s+=\s+(.*)$", _budget_filter((MODULE / "main.tf").read_text()),
                     re.M).group(1)
    m = re.fullmatch(r"local\.account_scope \? (\S+) : (\[for p in data\.google_project\.guarded"
                     r' : "projects/\$\{p\.number\}"\])', line)
    assert m, line
    account_scope = scope == "account"
    if account_scope:
        return None if m.group(1) == "null" else m.group(1)
    return [f"projects/{p}" for p in guarded]


def test_budget_scope_defaults_to_the_whole_account_and_only_takes_two_values():
    for folder in (MODULE, GUARD_ROOT):
        v = _variable(folder, "budget_scope")
        assert re.search(r'^\s+default\s*=\s*"account"$', v, re.M), folder
        assert "type        = string" in v, folder
    v = _variable(MODULE, "budget_scope")
    assert 'condition     = contains(["account", "projects"], var.budget_scope)' in v
    main = (MODULE / "main.tf").read_text()
    assert re.search(r'^\s+account_scope = var\.budget_scope == "account"$', main, re.M)
    root = _tf(GUARD_ROOT)
    assert re.search(r"^\s+budget_scope\s+= var\.budget_scope$", root, re.M)
    assert re.search(r'^budget_scope = "account"$',
                     (GUARD_ROOT / "example.tfvars").read_text(), re.M)


def _validation_condition(name: str) -> str:
    return re.search(r"condition\s+=\s+(.*)$", _variable(MODULE, name), re.M).group(1)


@pytest.mark.parametrize("value,ok", [("account", True), ("projects", True),
                                      ("Account", False), ("project", False), ("", False),
                                      ("billing", False), ("account,projects", False)])
def test_budget_scope_validation_rejects_other_values(value, ok):
    # contains(["account", "projects"], var.budget_scope), evaluated on the listed values.
    m = re.fullmatch(r"contains\((\[.*?\]), var\.budget_scope\)",
                     _validation_condition("budget_scope"))
    assert m
    allowed = json.loads(m.group(1))
    assert allowed == ["account", "projects"]
    assert (value in allowed) is ok


def test_account_scope_renders_no_projects_filter():
    assert _projects_filter("account") is None
    main = (MODULE / "main.tf").read_text()
    bf = _budget_filter(main)
    # Everything else in the filter is the same for both scopes.
    assert 'calendar_period        = "MONTH"' in bf
    assert 'credit_types_treatment = "INCLUDE_ALL_CREDITS"' in bf
    assert len(re.findall(r"^\s+projects\s+=", bf, re.M)) == 1
    # No project lookup with the account scope.
    assert "for_each = local.account_scope ? toset([]) : toset(var.guarded_projects)" in main


def _display_name(scope: str, guarded, budget=45, alert=10) -> str:
    """The budget's display name for a scope, rendered from the module's budget_name local
    and cut at 60 characters as display_name does."""
    main = (MODULE / "main.tf").read_text()
    assert "display_name = substr(local.budget_name, 0, 60)" in main
    m = re.search(r'^\s+budget_name\s+= local\.account_scope \? "(.*?)" : "(.*)"$', main, re.M)
    assert m, "budget_name local missing"
    template = m.group(1) if scope == "account" else m.group(2)
    rendered = (template.replace('${join(",", var.guarded_projects)}', ",".join(guarded))
                .replace("${var.budget_usd}", str(budget))
                .replace("${var.alert_usd}", str(alert)))
    assert "${" not in rendered, rendered
    return rendered[:60]


def test_display_name_says_the_scope_and_keeps_the_alert_figure():
    assert _display_name("account", ["example-gcp-project"]) == \
        "compute guard whole account stop vms 45 alert 10"
    # A typical one-project name fits whole, alert figure included.
    name = _display_name("projects", ["example-gcp-project"])
    assert name == "guard example-gcp-project stop 45 alert 10"
    # The longest project ID GCP allows (30 characters) still keeps the alert figure.
    long_id = "a" * 30
    assert _display_name("projects", [long_id]).endswith("stop 45 alert 10")


def test_projects_scope_keeps_the_per_project_filter():
    assert _projects_filter("projects") == ["projects/proj-a", "projects/proj-b"]
    main = (MODULE / "main.tf").read_text()
    assert 'data "google_project" "guarded"' in main


def test_scope_never_changes_what_can_be_stopped():
    # The function, the stop-only role and its grant follow guarded_projects whatever the
    # scope; the scope is not passed to the function, so it cannot change what is stopped.
    main = (MODULE / "main.tf").read_text()
    assert 'GUARDED_PROJECTS = join(",", var.guarded_projects)' in main
    for res in ("google_project_iam_custom_role\" \"stop_only", "google_project_iam_member\" \"guard_stop_only"):
        m = re.search(rf'^resource "{res}" \{{\n(.*?)^\}}', main, re.M | re.S)
        assert m and "for_each = toset(var.guarded_projects)" in m.group(1), res
    assert "budget_scope" not in FUNCTION.read_text()


def test_budget_alert_threshold_rules_are_unchanged():
    main = (MODULE / "main.tf").read_text()
    assert "thresholds = sort(distinct([var.alert_usd / var.budget_usd, 0.9, 1.0]))" in main
    assert "for_each = local.thresholds" in main
    assert "threshold_percent = threshold_rules.value" in main
    assert 'spend_basis       = "CURRENT_SPEND"' in main


def test_the_budget_feeds_the_function():
    main = (MODULE / "main.tf").read_text()
    assert "pubsub_topic   = google_pubsub_topic.budget.id" in main
    assert "display_name = substr(local.budget_name, 0, 60)" in main
    assert "billing-budget-alert@system.gserviceaccount.com" in main
    for env in ("GUARDED_PROJECTS", "NEVER_STOP", "LABEL_KEY", "LABEL_VALUE"):
        assert re.search(rf"^\s+{env}\s+=", main, re.M), env
    # Only Google-internal callers (Eventarc) reach the function; no bytecode in the zip.
    assert re.search(r'^\s+ingress_settings = "ALLOW_INTERNAL_ONLY"$', main, re.M)
    assert 'excludes    = ["__pycache__", "__pycache__/*"]' in main


def test_the_guard_account_gets_only_the_roles_it_needs():
    roles = re.findall(r'role\s+=\s+"(roles/[^"]+)"', _tf(MODULE))
    assert sorted(roles) == ["roles/eventarc.eventReceiver", "roles/pubsub.publisher",
                             "roles/run.invoker"]
    tf = _tf(MODULE)
    assert "instanceAdmin" not in tf and "roles/compute." not in tf
    # Compute access is a custom role per guarded project with list and stop only.
    m = re.search(r'^resource "google_project_iam_custom_role" "stop_only" \{\n(.*?)^\}', tf,
                  re.M | re.S)
    assert m, "custom role missing"
    assert "for_each = toset(var.guarded_projects)" in m.group(1)
    assert 'role_id     = "computeGuardStopOnly"' in m.group(1)
    assert re.search(r'^\s+permissions = \["compute\.instances\.list", '
                     r'"compute\.instances\.stop"\]$', m.group(1), re.M)
    assert len(re.findall(r"compute\.[a-zA-Z]+\.[a-zA-Z]+", m.group(1))) == 2
    m = re.search(r'^resource "google_project_iam_member" "guard_stop_only" \{\n(.*?)^\}', tf,
                  re.M | re.S)
    assert m and "role    = google_project_iam_custom_role.stop_only[each.value].name" in m.group(1)
    assert "billing.projectManager" not in tf and "billingbudgets.admin" not in tf
    # Additive grants only: nothing here replaces another member's access.
    assert not re.search(r'resource "google_[a-z0-9_]*iam_(binding|policy)"', tf)
    assert 'resource "google_project" ' not in tf  # the host project is an input
    assert "disable_on_destroy = false" in tf


def test_host_apis_include_iam_and_resource_manager_and_iam_waits_for_them():
    main = (MODULE / "main.tf").read_text()
    apis = re.search(r"host_apis = toset\(\[(.*?)\]\)", main, re.S).group(1)
    for api in ("iam.googleapis.com", "cloudresourcemanager.googleapis.com"):
        assert f'"{api}"' in apis, api
    tenant = (INFRA / "modules" / "tenant" / "main.tf").read_text()
    assert '"iam.googleapis.com"' in tenant and '"cloudresourcemanager.googleapis.com"' in tenant
    # The service account and every IAM resource wait for the APIs to be on.
    for m in re.finditer(r'^resource "([a-z0-9_]+)" "([a-z0-9_]+)" \{\n(.*?)^\}', main,
                         re.M | re.S):
        if m.group(1) == "google_service_account" or "iam" in m.group(1):
            assert re.search(r"depends_on = \[google_project_service\.host_api",
                             m.group(3)), m.group(1) + "." + m.group(2)


def test_everything_that_takes_labels_has_them():
    takes_labels = ("google_storage_bucket", "google_pubsub_topic",
                    "google_cloudfunctions2_function")
    for m in re.finditer(r'^resource "([a-z0-9_]+)" "[a-z0-9_]+" \{\n(.*?)^\}', _tf(MODULE),
                         re.M | re.S):
        if m.group(1) in takes_labels:
            assert re.search(r"^\s+labels\s+=\s+local\.labels", m.group(2), re.M), m.group(0)[:80]


def test_the_root_passes_every_required_module_variable():
    m = re.search(r'^module "compute_guard" \{\n(.*?)^\}', _tf(GUARD_ROOT), re.M | re.S)
    args = set(re.findall(r"^\s+([a-z0-9_]+)\s*=", m.group(1), re.M)) - {"source"}
    variables = dict(re.findall(r'^variable "([a-z0-9_]+)" \{\n(.*?)^\}', _tf(MODULE), re.M | re.S))
    assert args <= set(variables), args - set(variables)
    required = {k for k, body in variables.items() if not re.search(r"^\s+default\s*=", body, re.M)}
    assert required <= args, required - args


def test_no_billing_id_email_or_secret_in_any_file_and_no_state():
    for p in ALL_FILES:
        text = p.read_text(encoding="utf-8")
        assert not re.search(
            r"\b(?!0{6}-0{6}-0{6})[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}-[0-9A-Fa-f]{6}\b", text), p
        emails = set(re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", text))
        assert emails <= {"billing-budget-alert@system.gserviceaccount.com"}, (p, emails)
        assert not re.search(r"(?i)(api[_-]?key|secret|password|private[_-]?key)\s*=", text), p
        assert "BEGIN " not in text and "PRIVATE KEY" not in text, p
    tv = (GUARD_ROOT / "example.tfvars").read_text()
    assert 'billing_account_id = "000000-000000-000000"' in tv
    assert "default" not in _variable(MODULE, "billing_account_id")
    assert "\n*.tfstate\n" in (GUARD_ROOT / ".gitignore").read_text()
    assert "\n*.tfvars\n" in (GUARD_ROOT / ".gitignore").read_text()


def test_the_function_deps_are_pinned_like_the_kill_switch():
    reqs = (MODULE / "function" / "requirements.txt").read_text().split()
    assert "functions-framework==3.*" in reqs
    assert [r for r in reqs if r.startswith("google-cloud-compute==")]
    assert all("==" in r for r in reqs)


# ---- the function's decision logic -------------------------------------------------------

CFG = {"guarded_projects": ["proj-a"], "never_stop": ["bcl-*", "*emberhold*"],
       "label_key": "cost-guard", "label_value": "stop"}
OPTED = {"cost-guard": "stop"}


def _inst(name, status="RUNNING", labels=OPTED, project="proj-a", zone="us-central1-a"):
    return {"project": project, "zone": zone, "name": name, "status": status,
            "labels": dict(labels)}


FLEET = [
    _inst("agentflow-verify-1"),
    _inst("bcl-wild-1"),                      # labelled by mistake: still protected
    _inst("old-emberhold-town"),
    _inst("unlabelled-box", labels={}),
    _inst("wrong-value", labels={"cost-guard": "keep"}),
    _inst("already-stopped", status="TERMINATED"),
    _inst("other-project", project="proj-b"),
]


class Recorder:
    def __init__(self, fleet):
        self.fleet, self.stopped, self.listed = fleet, [], []

    def list_instances(self, project):
        self.listed.append(project)
        return [i for i in self.fleet if i["project"] == project]

    def stop_instance(self, project, zone, name):
        self.stopped.append((project, zone, name))


def _stops(decisions):
    return sorted(d["name"] for d in decisions if d["action"] == "stop")


def test_below_budget_does_nothing():
    rec = Recorder(FLEET)
    assert cg.run({"costAmount": 44.99, "budgetAmount": 45}, CFG, rec.list_instances,
                  rec.stop_instance) == []
    assert rec.stopped == [] and rec.listed == []
    assert cg.plan({"costAmount": 0, "budgetAmount": 45}, FLEET, CFG) == []


def test_below_budget_builds_no_google_client(monkeypatch):
    def boom(cfg):
        raise AssertionError("no Google client when under budget")
    monkeypatch.setattr(cg, "_compute_clients", boom)
    monkeypatch.setenv("GUARDED_PROJECTS", "proj-a")
    data = base64.b64encode(json.dumps({"costAmount": 3, "budgetAmount": 45}).encode())

    class Event:
        def __init__(self):
            self.data = {"message": {"data": data}}

    assert cg.compute_guard(Event()) == []


@pytest.mark.parametrize("cost", [45, 45.0, 60.5])
def test_at_or_above_budget_stops_only_labelled_running_instances(cost):
    rec = Recorder(FLEET)
    decisions = cg.run({"costAmount": cost, "budgetAmount": 45}, CFG, rec.list_instances,
                       rec.stop_instance)
    assert rec.stopped == [("proj-a", "us-central1-a", "agentflow-verify-1")]
    assert _stops(decisions) == ["agentflow-verify-1"]
    assert rec.listed == ["proj-a"]  # proj-b is not guarded and is never listed
    reasons = {d["name"]: d["reason"] for d in decisions}
    assert reasons["bcl-wild-1"] == "name matches a never-stop pattern"
    assert reasons["old-emberhold-town"] == "name matches a never-stop pattern"
    assert reasons["unlabelled-box"] == reasons["wrong-value"] == "not opted in"
    assert reasons["already-stopped"].startswith("not running")


def test_same_rule_as_the_kill_switch():
    # kill_switch/main.py: under budget iff float(costAmount) < float(budgetAmount), with
    # defaults 0 and 1.
    assert not cg.over_budget({"costAmount": 0.5, "budgetAmount": 1})
    assert cg.over_budget({"costAmount": "45", "budgetAmount": "45"})
    assert not cg.over_budget({})
    assert cg.over_budget({"costAmount": 2})
    ks = (INFRA / "harness" / "g0" / "pilot" / "kill_switch" / "main.py").read_text()
    rule = 'float(d.get("costAmount", 0)) < float(d.get("budgetAmount", 1))'
    assert rule in ks
    assert 'float(budget.get("costAmount", 0)) < float(budget.get("budgetAmount", 1))' in \
        FUNCTION.read_text()


@pytest.mark.parametrize("name", ["bcl-wild-1", "BCL-Wild-1", "bcl-", "town-emberhold-2"])
def test_a_labelled_game_vm_is_never_stopped(name):
    assert cg.decide(_inst(name), CFG)[0] == "skip"
    rec = Recorder([_inst(name)])
    cg.run({"costAmount": 999, "budgetAmount": 45}, CFG, rec.list_instances, rec.stop_instance)
    assert rec.stopped == []


def test_bcl_wild_1_is_protected_even_with_an_empty_never_stop_setting():
    cfg = cg.config_from_env({"GUARDED_PROJECTS": "proj-a", "NEVER_STOP": ""})
    assert cfg["never_stop"] == ["bcl-*", "*emberhold*"]
    assert cg.decide(_inst("bcl-wild-1"), cfg) == ("skip", "name matches a never-stop pattern")
    cfg = cg.config_from_env({"GUARDED_PROJECTS": " proj-a , proj-b ", "NEVER_STOP": "x-*,y"})
    assert cfg["guarded_projects"] == ["proj-a", "proj-b"]
    assert cfg["never_stop"] == ["bcl-*", "*emberhold*", "x-*", "y"]
    assert cfg["label_key"] == "cost-guard" and cfg["label_value"] == "stop"
    cfg = cg.config_from_env({"NEVER_STOP": "bcl-*,x"})  # a repeated default is listed once
    assert cfg["never_stop"] == ["bcl-*", "*emberhold*", "x"]


@pytest.mark.parametrize("never_stop", ["agentflow-db", "agentflow-db,other-*"])
def test_an_override_adds_to_the_defaults_and_never_replaces_them(never_stop):
    cfg = cg.config_from_env({"GUARDED_PROJECTS": "proj-a", "NEVER_STOP": never_stop})
    assert cfg["never_stop"][:2] == ["bcl-*", "*emberhold*"]
    fleet = [_inst("bcl-wild-1"), _inst("old-emberhold-town"), _inst("agentflow-db"),
             _inst("agentflow-verify-1")]
    rec = Recorder(fleet)
    cg.run({"costAmount": 999, "budgetAmount": 45}, cfg, rec.list_instances, rec.stop_instance)
    assert rec.stopped == [("proj-a", "us-central1-a", "agentflow-verify-1")]
    # Even a hand-built cfg that leaves the defaults out cannot make the game VM stoppable.
    assert cg.decide(_inst("bcl-wild-1"), dict(CFG, never_stop=["agentflow-db"]))[0] == "skip"


def test_no_guarded_projects_means_nothing_is_listed_or_stopped():
    rec = Recorder(FLEET)
    cfg = dict(CFG, guarded_projects=[])
    assert cg.run({"costAmount": 50, "budgetAmount": 45}, cfg, rec.list_instances,
                  rec.stop_instance) == []
    assert rec.listed == [] and rec.stopped == []


def test_one_failing_project_does_not_spare_the_others(capsys):
    cfg = dict(CFG, guarded_projects=["broken", "proj-a"])
    rec = Recorder(FLEET)

    def lister(project):
        if project == "broken":
            raise RuntimeError("permission denied")
        return rec.list_instances(project)

    def stopper(project, zone, name):
        raise RuntimeError("quota")

    decisions = cg.run({"costAmount": 50, "budgetAmount": 45}, cfg, lister, stopper)
    assert [d["action"] for d in decisions if d["name"] == "agentflow-verify-1"] == ["stop_failed"]
    lines = [json.loads(l) for l in capsys.readouterr().out.splitlines()]
    assert lines[0] == {"event": "list_failed", "project": "broken", "error": "permission denied"}
    assert all(l["event"] == "decision" for l in lines[1:]) and len(lines) == 1 + 6


def test_each_decision_is_one_json_line(capsys):
    rec = Recorder(FLEET)
    cg.run({"costAmount": 46, "budgetAmount": 45}, CFG, rec.list_instances, rec.stop_instance)
    lines = [json.loads(l) for l in capsys.readouterr().out.splitlines()]
    assert len(lines) == 6
    assert {"event", "project", "zone", "name", "action", "reason", "cost", "budget"} <= set(
        lines[0])


class _FakeInstance:
    def __init__(self, name, status, labels):
        self.name, self.status, self.labels = name, status, labels


class _FakeScoped:
    def __init__(self, instances):
        self.instances = instances


def _fake_compute_v1(monkeypatch):
    calls = {"requests": [], "partial": [], "stops": []}

    class AggregatedListInstancesRequest:
        def __init__(self, project, return_partial_success=False):
            self.project = project
            self.return_partial_success = return_partial_success

    class InstancesClient:
        def aggregated_list(self, request):
            calls["requests"].append(request.project)
            calls["partial"].append(request.return_partial_success)
            return iter([
                ("zones/us-central1-a", _FakeScoped([
                    _FakeInstance("agentflow-verify-1", "RUNNING", {"cost-guard": "stop"}),
                    _FakeInstance("unlabelled-box", "RUNNING", {}),
                    _FakeInstance("wrong-value", "RUNNING", {"cost-guard": "keep"}),
                ])),
                ("zones/europe-west1-b", _FakeScoped([
                    _FakeInstance("bcl-wild-1", "RUNNING", {"cost-guard": "stop", "app": "game"}),
                ])),
                ("regions/us-central1", _FakeScoped([])),  # a scope with no instances
            ])

        def stop(self, **kwargs):
            calls["stops"].append(kwargs)

    compute_v1 = types.ModuleType("google.cloud.compute_v1")
    compute_v1.InstancesClient = InstancesClient
    compute_v1.AggregatedListInstancesRequest = AggregatedListInstancesRequest
    google = types.ModuleType("google")
    cloud = types.ModuleType("google.cloud")
    google.cloud, cloud.compute_v1 = cloud, compute_v1
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.cloud", cloud)
    monkeypatch.setitem(sys.modules, "google.cloud.compute_v1", compute_v1)
    return calls


def test_compute_clients_list_parses_zones_prefilters_labels_and_stops(monkeypatch):
    calls = _fake_compute_v1(monkeypatch)
    list_instances, stop_instance = cg._compute_clients(CFG)
    found = list(list_instances("proj-a"))
    assert calls["requests"] == ["proj-a"]
    assert calls["partial"] == [True]  # one unreadable zone does not fail the whole project
    # Only opted-in instances come back; the zone key's last part is the zone.
    assert found == [
        {"project": "proj-a", "zone": "us-central1-a", "name": "agentflow-verify-1",
         "status": "RUNNING", "labels": {"cost-guard": "stop"}},
        {"project": "proj-a", "zone": "europe-west1-b", "name": "bcl-wild-1",
         "status": "RUNNING", "labels": {"cost-guard": "stop", "app": "game"}},
    ]
    stop_instance("proj-a", "us-central1-a", "agentflow-verify-1")
    assert calls["stops"] == [{"project": "proj-a", "zone": "us-central1-a",
                               "instance": "agentflow-verify-1"}]
    # End to end through run(): the labelled game VM is listed but never stopped.
    calls["stops"].clear()
    decisions = cg.run({"costAmount": 50, "budgetAmount": 45}, CFG, list_instances,
                       stop_instance)
    assert calls["stops"] == [{"project": "proj-a", "zone": "us-central1-a",
                               "instance": "agentflow-verify-1"}]
    assert {d["name"]: d["action"] for d in decisions} == {"agentflow-verify-1": "stop",
                                                           "bcl-wild-1": "skip"}


def test_the_function_never_deletes_starts_or_touches_billing():
    tree = ast.parse(FUNCTION.read_text())
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    called = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
              for n in ast.walk(tree) if isinstance(n, ast.Call)}
    forbidden = {"delete", "start", "insert", "reset", "resume", "suspend", "set_labels",
                 "update", "patch", "updateBillingInfo", "update_billing_info", "projects"}
    assert not (attrs | called) & forbidden, (attrs | called) & forbidden
    assert "stop" in attrs
    imports = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imports |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not [i for i in imports if "billing" in i or "googleapiclient" in i], imports
    strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)
               and isinstance(n.value, str)]
    code_strings = [s for s in strings if "\n" not in s]  # docstrings may say "never billing"
    assert not [s for s in code_strings if "billing" in s.lower() or "delete" in s.lower()]
    code = re.sub(r"#.*", "", FUNCTION.read_text())
    code = re.sub(r'"""(.*?)"""', "", code, flags=re.S)
    assert not re.search(r"(?i)billing|\.delete\(|\.start\(", code)


# ---- tofu fmt and validate, when a binary is installed -----------------------------------

TOFU = shutil.which("tofu") or shutil.which("terraform")


@pytest.mark.skipif(TOFU is None, reason="neither tofu nor terraform is installed")
def test_tofu_fmt_and_validate(tmp_path):
    for folder in (MODULE, GUARD_ROOT):
        fmt = subprocess.run([TOFU, "fmt", "-check", "-recursive", str(folder)],
                             capture_output=True, text=True)
        assert fmt.returncode == 0, fmt.stdout + fmt.stderr
    copy = tmp_path / "infra"
    shutil.copytree(INFRA, copy, ignore=shutil.ignore_patterns(".terraform", "__pycache__"))
    work = copy / GUARD_ROOT.relative_to(INFRA)
    init = subprocess.run([TOFU, "init", "-backend=false", "-input=false"], cwd=work,
                          capture_output=True, text=True)
    if init.returncode != 0:
        pytest.skip(f"provider download failed, nothing validated: {init.stderr[-300:]}")
    val = subprocess.run([TOFU, "validate", "-no-color"], cwd=work, capture_output=True,
                         text=True)
    assert val.returncode == 0, val.stdout + val.stderr


def test_readme_says_which_scope_is_in_force_and_what_45_does_not_cap():
    readme = (GUARD_ROOT / "README.md").read_text(encoding="utf-8")
    cap = readme.split("## What $45 does and does not cap", 1)[1].split("\n## ", 1)[0]
    assert 'With `budget_scope = "account"` (the default)' in cap
    assert "whole account's" in cap and "It does not cap the account total" in cap
    assert "can still carry the account past $50" in cap
    assert "INCLUDE_ALL_CREDITS" in cap and "fires later" in cap
    # No sentence may claim the guard keeps the account under the $50 ceiling.
    assert "keeps labelled compute from carrying" not in readme
    assert "register F-20" in readme
    assert "Open question" not in readme
    assert "compute guard whole account" in readme


def test_register_records_the_account_scope_as_a_new_row():
    register = (ROOT / "docs/decisions/standing-grants-and-decisions-register.md").read_text(
        encoding="utf-8")
    rows = {line.split(" | ", 1)[0][2:]: line for line in register.splitlines()
            if re.match(r"^\| F-\d+ \|", line)}
    assert len(re.findall(r"^\| F-20 \|", register, re.M)) == 1
    f20 = rows["F-20"]
    assert 'budget_scope = "account"' in f20
    assert 'budget_scope = "projects"' in f20 and "tofu destroy" in f20
    assert "2026-12-13 01:03Z" in f20 and "Reversible" in f20
    assert f20.rstrip().endswith("| coded, awaiting the owner's apply |")
    # F-18 is append-only: only its status points at F-20 for the scope.
    f18 = rows["F-18"]
    assert "budget_scope" not in f18
    assert "decided by F-20" in f18.rsplit(" | ", 1)[1]
