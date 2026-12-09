import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from _tooling import BASH, bash_path


ROOT = Path(__file__).resolve().parents[1]
FINOPS = ROOT / "plugins" / "finops"
DEPLOY = FINOPS / "deploy"
INSTALLER = FINOPS / "install-api.sh"
TASK_RENDERER = FINOPS / "scheduled-tasks" / "render_tasks.py"
ONBOARDING = ROOT / "docs" / "ONBOARDING.md"
AGENT_ID = "/subscriptions/s/resourceGroups/r/providers/Microsoft.App/agents/a"


def _renderer(monkeypatch):
    spec = importlib.util.spec_from_file_location("finops_task_renderer_deploy", TASK_RENDERER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("AGENT_RESOURCE_ID", AGENT_ID)
    monkeypatch.setenv("TASK_AGENT_NAME", "finops-investigator")
    return module


def test_select_tasks_defaults_to_all(monkeypatch):
    module = _renderer(monkeypatch)
    tasks = module.load_manifest()
    monkeypatch.delenv("TASK_IDS", raising=False)
    assert module.select_tasks(tasks) == tasks
    assert module.select_tasks(tasks, "all") == tasks
    assert module.select_tasks(tasks, "ALL") == tasks


def test_select_tasks_subset_and_unknown(monkeypatch):
    module = _renderer(monkeypatch)
    tasks = module.load_manifest()
    chosen = module.select_tasks(tasks, " cost-optimization-report , cost-anomaly ")
    assert {task["id"] for task in chosen} == {"cost-optimization-report", "cost-anomaly"}
    with pytest.raises(ValueError, match="Unknown TASK_IDS: nope"):
        module.select_tasks(tasks, "cost-anomaly,nope")


def test_install_plan_and_api_respect_task_ids(tmp_path, monkeypatch):
    module = _renderer(monkeypatch)
    monkeypatch.setenv("TASK_IDS", "cost-optimization-report")
    monkeypatch.setenv("COST_OPT_CRON", "0 9 * * 1")
    existing = tmp_path / "existing.json"
    existing.write_text(json.dumps({"value": []}))
    plan = tmp_path / "plan"

    module.write_install_plan(existing, plan)

    rows = (plan / "task-plan.tsv").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1
    assert "FinOps: Cost Optimization (Live Report, Weekly)" in rows[0]
    assert (plan / "task-count.txt").read_text(encoding="utf-8").strip() == "1"
    payloads = module.render_api_payloads()
    assert [p["name"] for p in payloads] == ["FinOps: Cost Optimization (Live Report, Weekly)"]
    assert payloads[0]["cronExpression"] == "0 9 * * 1"
    assert payloads[0]["agent"] == "finops-investigator"


def test_installer_supports_direct_plugin_install():
    script = INSTALLER.read_text(encoding="utf-8")
    assert 'PLUGIN_SOURCE="${PLUGIN_SOURCE:-marketplace}"' in script
    assert "/api/v2/plugins/install-direct" in script
    assert "autoUpdate" in script
    assert "task-count.txt" in script
    assert 'TASK_IDS="${TASK_IDS:-all}"' in script


def test_deploy_script_defaults_and_handoff():
    script = (DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    assert 'DEFAULT_AGENT_NAME="sre-finops-demo"' in script
    assert 'DEFAULT_LOCATION="centralus"' in script
    assert 'DEFAULT_RESOURCE_GROUP="SRE-FinOps-Demo"' in script
    # The manifest defaultCron is the single schedule source; deploy.sh must not override it.
    assert 'DEFAULT_COST_OPT_CRON' not in script
    assert 'COST_OPT_CRON="${COST_OPT_CRON:-}"' in script
    # install-api.sh treats AGENT_NAME as a task-agent alias; it must not leak in.
    assert "env -u AGENT_NAME" in script
    assert 'PLUGIN_SOURCE="${PLUGIN_SOURCE:-direct}"' in script
    # Only the three documented prompts.
    assert len(re.findall(r"^ask [A-Z_]+ \"", script, re.MULTILINE)) == 3


@pytest.mark.skipif(BASH is None, reason="working bash not available")
def test_deploy_scripts_parse():
    for path in (DEPLOY / "deploy.sh", INSTALLER):
        subprocess.run([BASH, "-n", bash_path(path)], check=True)


READER = "acdd72a7-3385-48ef-bd42-f606fba81ae7"
COST_MANAGEMENT_READER = "72fafb9e-0641-4937-9268-a91bfd8191a3"
LOG_ANALYTICS_READER = "73c42c96-874c-492b-b04d-ab87d138a893"
MONITORING_READER = "43d0d8ad-25c7-4714-9337-8ba259a9fe05"
MONITORING_CONTRIBUTOR = "749f88d5-cbae-40b8-bcfc-e573ddc772fa"
SRE_AGENT_ADMINISTRATOR = "e79298df-d852-4c6d-84f9-5d13249d1e55"
_GUID = re.compile(r"'([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})'")
_ROLE_ASSIGNMENT = re.compile(
    r"^resource (\w+) 'Microsoft\.Authorization/roleAssignments@[^']+' = (.*?)^[}\]]+\r?$",
    re.MULTILINE | re.DOTALL,
)


def _code(path):
    """Bicep source without // comments, so prose cannot satisfy or break an assertion."""
    lines = (DEPLOY / path).read_text(encoding="utf-8").splitlines()
    return "\n".join(line.split("//", 1)[0] for line in lines) + "\n"


def test_bicep_role_inventory_is_exactly_what_the_documents_list():
    main = _code("main.bicep")
    agent = _code("agent.bicep")

    # main.bicep: one loop, subscription scope, the four read-only roles and nothing else.
    assert "targetScope = 'subscription'" in main
    assert set(_GUID.findall(main)) == {
        READER,
        MONITORING_READER,
        LOG_ANALYTICS_READER,
        COST_MANAGEMENT_READER,
    }
    main_assignments = dict(_ROLE_ASSIGNMENT.findall(main))
    assert set(main_assignments) == {"subRoles"}
    assert "for roleId in roles" in main_assignments["subRoles"]
    assert "scope:" not in main_assignments["subRoles"]
    assert "principalId: agent.outputs.identityPrincipalId" in main_assignments["subRoles"]

    # agent.bicep runs inside the agent's resource group (module scope: rg).
    assert re.search(r"module agent 'agent\.bicep' = \{\s*name: [^\n]+\s*scope: rg\b", main)
    assert "targetScope" not in agent
    assert set(_GUID.findall(agent)) == {SRE_AGENT_ADMINISTRATOR, READER, MONITORING_CONTRIBUTOR}
    assert f"var monitoringContributor = '{MONITORING_CONTRIBUTOR}'" in agent
    assert f"var readerRole = '{READER}'" in agent
    assert f"var sreAgentAdministrator = '{SRE_AGENT_ADMINISTRATOR}'" in agent
    assignments = dict(_ROLE_ASSIGNMENT.findall(agent))
    assert set(assignments) == {"rgMonitoringContributor", "deployerAdmin", "uamiAgentReader"}

    def role_of(block):
        return re.search(r"roleDefinitions', (\w+)\)", block).group(1)

    # The one write-capable role: the agent identity, at the resource group and no wider.
    write_role = assignments["rgMonitoringContributor"]
    assert role_of(write_role) == "monitoringContributor"
    assert "scope:" not in write_role  # no explicit scope = the module's resource group
    assert "principalId: identity.properties.principalId" in write_role
    # Everything else in this file is scoped to the agent resource itself.
    assert role_of(assignments["uamiAgentReader"]) == "readerRole"
    assert "scope: sreAgent" in assignments["uamiAgentReader"]
    assert "principalId: identity.properties.principalId" in assignments["uamiAgentReader"]
    assert role_of(assignments["deployerAdmin"]) == "sreAgentAdministrator"
    assert "scope: sreAgent" in assignments["deployerAdmin"]
    assert "principalId: deployerObjectId" in assignments["deployerAdmin"]

    assert "Microsoft.App/agents@" in agent
    for forbidden in (
        "8e3af657-a8ff-443c-a75c-2fe8c4bcb635",  # Owner
        "b24988ac-6180-42a0-ab88-20f7382dd24c",  # Contributor
        "18d7d88d-d35e-4fb5-a5c3-7773c20a72d9",  # User Access Administrator
    ):
        assert forbidden not in main + agent


def test_the_write_capable_role_is_disclosed_wherever_the_deployment_is_described():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "| Monitoring Contributor | The agent's resource group only | deploy.sh |" in readme
    assert "The only non-read role" in readme

    onboarding = ONBOARDING.read_text(encoding="utf-8")
    deployed = onboarding[onboarding.index("## What gets deployed"):onboarding.index("## Option A")]
    row = next(line for line in deployed.splitlines() if "Monitoring Contributor" in line)
    assert "resource group" in row and "only write-capable role" in row

    header = (DEPLOY / "deploy.sh").read_text(encoding="utf-8").split("set -euo pipefail", 1)[0]
    assert "Monitoring Contributor" in header and "resource group only" in header
    for path in ("main.bicep", "agent.bicep"):
        text = (DEPLOY / path).read_text(encoding="utf-8")
        assert "Monitoring Contributor" in text, path
        assert "write-capable role" in text, path


def test_onboarding_doc_covers_both_paths():
    doc = ONBOARDING.read_text(encoding="utf-8")
    assert "## Option A: Automated" in doc
    assert "## Option B: Manual (portal)" in doc
    assert "deploy/deploy.sh" in doc
    assert "Autonomous" in doc and "finops-investigator" in doc
    assert "Install from URL" in doc
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "docs/ONBOARDING.md" in readme
