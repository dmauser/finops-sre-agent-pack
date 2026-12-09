"""Run the whole install-api.sh against a fake agent service.

`az` and `curl` are replaced by small fakes on PATH, so nothing leaves the machine. The
fake service is this test's reading of the agent API (routes, field names and that a new
task starts Active); it proves the installer's own flow, not the real service's behaviour.

Skipped on Windows: Git Bash rewrites `/subscriptions/...` values handed to a native
python, which is why the installer itself is documented as dry-run only there.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from _tooling import BASH


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "plugins" / "finops" / "install-api.sh"
AGENT_ID = "/subscriptions/s/resourceGroups/r/providers/Microsoft.App/agents/a"
TOKEN = "secret-token-value"
PAT = "github-pat-value"

pytestmark = pytest.mark.skipif(
    os.name == "nt" or BASH is None or shutil.which("python3") is None,
    reason="needs a POSIX bash and python3 on PATH",
)

FAKE_AZ = r'''
import json, sys
args = sys.argv[1:]
def option(name):
    return args[args.index(name) + 1] if name in args else ""
if args[:2] == ["account", "show"]:
    print("{}")
elif args[:2] == ["account", "get-access-token"]:
    print("__TOKEN__")
elif args[:2] == ["resource", "show"]:
    print(json.dumps({
        "properties": {
            "agentEndpoint": "https://agent.example/",
            "knowledgeGraphConfiguration": {"managedResources": ["/subscriptions/s"]},
        },
        "identity": {"userAssignedIdentities": {"/subscriptions/s/uami": {"principalId": "principal-1"}}},
    }))
elif args[:3] == ["role", "assignment", "list"]:
    print(json.dumps([{"roleDefinitionName": option("--role"), "scope": option("--scope")}]))
else:
    sys.exit("fake az: unexpected call " + " ".join(args))
'''

FAKE_CURL = r'''
import json, os, stat, sys
args = sys.argv[1:]
state_path = os.environ["FAKE_STATE"]
with open(state_path, encoding="utf-8") as handle:
    state = json.load(handle)
method = args[args.index("-X") + 1]
path = args[-1].replace("https://agent.example", "", 1)
body = None
header_ok = False
for index, arg in enumerate(args):
    if arg == "--data-binary":
        with open(args[index + 1][1:], encoding="utf-8") as handle:
            body = json.load(handle)
    if arg == "-H" and args[index + 1].startswith("@"):
        header_file = args[index + 1][1:]
        with open(header_file, encoding="utf-8") as handle:
            header_ok = handle.read() == "Authorization: Bearer __TOKEN__\n"
        header_ok = header_ok and stat.S_IMODE(os.stat(header_file).st_mode) == 0o600
state["calls"].append(method + " " + path)
state["argv"].append(" ".join(args))

def reply(code, payload=None):
    with open(state_path, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    sys.stdout.write(json.dumps({} if payload is None else payload) + "\n" + str(code))
    sys.exit(0)

if not header_ok:
    reply(401, {"error": "authorization header file missing, wrong, or not owner-only"})
tasks = state["tasks"]
SKILLS = [
    "finops-cost-anomaly-detection", "finops-rightsizing-advisor", "finops-waste-finder",
    "finops-commitment-advisor", "finops-kpi-scorecard", "finops-cost-allocation",
    "finops-budget-governance", "finops-budget-editor", "finops-cost-optimization-report",
    "finops-for-ai", "finops-sre-agent", "finops-carbon-optimization",
    "finops-cost-vs-reliability", "finops-cost-estimator", "finops-managed-scope",
    "finops-report-renderer",
]
if path == "/api/v2/plugins/installations":
    reply(200, {"value": [{"metadata": {"name": "finops"}, "spec": {
        "pluginName": "finops", "importedSkills": [{"skillName": name} for name in SKILLS]}}]
        if state["plugin"] else []})
if path == "/api/v2/plugins/install-direct" and method == "POST":
    state["plugin"] = body
    reply(200, {"success": True})
if path.startswith("/api/v1/extendedAgent/systemtools"):
    reply(200, [{"name": name} for name in (
        "RunAzCliReadCommands", "ExecutePythonCode", "ListReports", "GetReport", "SaveReport")])
if path.startswith("/api/v2/extendedAgent/agents/"):
    if method == "GET":
        reply(200, state["agent"]) if state["agent"] else reply(404)
    if "dryRun=true" not in path:
        state["agent"] = body
    reply(200)
if path == "/api/v1/scheduledtasks":
    if method == "GET":
        reply(200, {"value": tasks})
    task = dict(body, id="t%d" % (len(state["created"]) + 1), status="Active")
    state["created"].append(task["id"])
    tasks.append(task)
    reply(201, {"taskId": task["id"]})
if path.startswith("/api/v1/scheduledtasks/"):
    parts = path.split("/")[4:]
    task = next((item for item in tasks if item["id"] == parts[0]), None)
    if task is None:
        reply(404)
    if method == "DELETE":
        tasks.remove(task)
        reply(204)
    if method == "PUT":
        task.update(body)
        reply(200)
    if parts[1:] == ["pause"]:
        if os.environ.get("FAKE_PAUSE_FAILS") == "1":
            reply(503, {"error": "busy"})
        task["status"] = "Paused"
        reply(200)
    if parts[1:] == ["resume"]:
        task["status"] = "Active"
        reply(200)
reply(500, {"error": "fake service: unexpected " + method + " " + path})
'''


class Service:
    """A fake agent service plus the `az` and `curl` commands that reach it."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.work = tmp_path / "tmp"
        self.work.mkdir()
        self.state_path = tmp_path / "state.json"
        self.state_path.write_text(
            json.dumps(
                {"calls": [], "argv": [], "tasks": [], "created": [], "agent": None, "plugin": None}
            ),
            encoding="utf-8",
        )
        for name, source in (("az", FAKE_AZ), ("curl", FAKE_CURL)):
            script = tmp_path / f"fake_{name}.py"
            script.write_text(source.replace("__TOKEN__", TOKEN), encoding="utf-8")
            command = self.bin / name
            command.write_text(
                f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8"
            )
            command.chmod(command.stat().st_mode | stat.S_IXUSR)

    def state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def task(self, name_part):
        return next(task for task in self.state()["tasks"] if name_part in task["name"])

    def install(self, **environment):
        base = {
            # The fakes come first, so the real az and curl are never reached.
            "PATH": f"{self.bin}:{Path(shutil.which('python3')).parent}:/usr/bin:/bin",
            "HOME": str(self.tmp),
            "TMPDIR": str(self.work),
            "FAKE_STATE": str(self.state_path),
            "AGENT_RESOURCE_ID": AGENT_ID,
            "PLUGIN_SOURCE": "direct",
            "TASK_IDS": "cost-anomaly,cost-optimization-report",
            "API_RETRY_SECONDS": "0",
        }
        return subprocess.run(
            [BASH, str(INSTALLER)],
            env={**base, **environment},
            cwd=self.tmp,
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.fixture
def service(tmp_path):
    return Service(tmp_path)


def test_fresh_install_creates_paused_tasks_and_never_exposes_the_token(service):
    result = service.install(GITHUB_PAT=PAT, REPO_SLUG="contoso/finops-fork")

    assert result.returncode == 0, result.stdout + result.stderr
    state = service.state()
    assert [task["status"] for task in state["tasks"]] == ["Paused", "Paused"]
    assert state["plugin"] == {
        "sourceUrl": "https://github.com/contoso/finops-fork",
        "pathInRepo": "plugins/finops",
        "autoUpdate": True,
        "credentials": {"authMethod": "pat", "pat": PAT},
    }
    # The fake curl answers 401 unless the header came from an owner-only file, so reaching
    # this point shows every request used it. Neither secret was ever a process argument
    # or printed, and the work directory that held them is gone.
    assert state["argv"] and all(TOKEN not in argv and PAT not in argv for argv in state["argv"])
    assert all("-H @" in argv for argv in state["argv"])
    for secret in (TOKEN, PAT):
        assert secret not in result.stdout + result.stderr
    assert list(service.work.iterdir()) == []


def test_rerun_without_variables_keeps_what_the_first_install_configured(service):
    first = service.install(
        CRON="0 6 * * 5",
        MODEL_TIER="Fast",
        ALERT_EMAIL="finops@contoso.com",
        GITHUB_REPO="contoso/platform",
        FINOPS_CONNECTORS="outlook",
        ENABLE_TASKS="1",
    )
    assert first.returncode == 0, first.stdout + first.stderr
    before = service.state()
    assert [task["status"] for task in before["tasks"]] == ["Active", "Active"]

    second = service.install()  # the documented update command passes no settings

    assert second.returncode == 0, second.stdout + second.stderr
    after = service.state()
    assert after["tasks"] == before["tasks"]
    anomaly = service.task("Anomaly")
    assert anomaly["cronExpression"] == "0 6 * * 5"
    assert anomaly["modelTier"] == "Fast"
    assert "email `finops@contoso.com` with subject" in anomaly["agentPrompt"]
    assert "merged PRs from `contoso/platform`" in anomaly["agentPrompt"]
    assert after["agent"]["properties"]["connectors"] == ["outlook"]
    assert "kept schedule '0 6 * * 5'" in second.stdout
    assert "kept model tier 'Fast'" in second.stdout
    assert "kept email recipient 'finops@contoso.com'" in second.stdout
    assert "kept GitHub repository 'contoso/platform'" in second.stdout
    assert "kept installed connectors: outlook" in second.stderr

    third = service.install(RESET_TASK_SETTINGS="1")

    assert third.returncode == 0, third.stdout + third.stderr
    anomaly = service.task("Anomaly")
    assert anomaly["cronExpression"] == "0 14 * * *"
    assert anomaly["modelTier"] == "ReasoningHeavy"
    assert "finops@contoso.com" not in anomaly["agentPrompt"]
    assert anomaly["status"] == "Active"  # task state is never reset


def test_a_task_that_cannot_be_paused_is_not_left_running(service):
    result = service.install(FAKE_PAUSE_FAILS="1")

    assert result.returncode == 1
    state = service.state()
    assert state["created"] == ["t1"]  # stopped at the first task
    assert state["tasks"] == []  # ... which was deleted rather than left Active
    assert state["calls"][-4:] == [
        "POST /api/v1/scheduledtasks/t1/pause",
        "POST /api/v1/scheduledtasks/t1/pause",
        "POST /api/v1/scheduledtasks/t1/pause",
        "DELETE /api/v1/scheduledtasks/t1",
    ]
    assert "The task was removed again" in result.stderr
    assert list(service.work.iterdir()) == []

    again = service.install()  # the re-run starts clean and ends with paused tasks
    assert again.returncode == 0, again.stdout + again.stderr
    assert [task["status"] for task in service.state()["tasks"]] == ["Paused", "Paused"]


def test_auto_update_off_and_retired_task_left_without_its_replacement(service):
    state = service.state()
    state["tasks"].append(
        {"id": "old", "name": "FinOps: Rightsizing Review (Weekly)",
         "agent": "finops-investigator", "status": "Active"}
    )
    service.state_path.write_text(json.dumps(state), encoding="utf-8")

    result = service.install(PLUGIN_AUTO_UPDATE="0", TASK_IDS="cost-optimization-report")

    assert result.returncode == 0, result.stdout + result.stderr
    assert service.state()["plugin"]["autoUpdate"] is False
    assert "auto-update off" in result.stdout
    assert "Leaving retired task 'FinOps: Rightsizing Review (Weekly)' in place" in result.stdout
    assert service.task("Rightsizing Review")["status"] == "Active"

    result = service.install(TASK_IDS="rightsizing-savings-report")

    assert result.returncode == 0, result.stdout + result.stderr
    names = [task["name"] for task in service.state()["tasks"]]
    assert "FinOps: Rightsizing Review (Weekly)" not in names
    assert any("Rightsizing Savings" in name for name in names)
