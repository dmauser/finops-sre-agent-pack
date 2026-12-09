"""Regression tests for the installer hardening in v0.4.4.

Every test runs the real code from install-api.sh, deploy.sh or render_tasks.py against
stubs: no test calls az, curl or the network. What the stubs cannot show is said in the
test that relies on them.
"""

import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path

import pytest
from _tooling import BASH, PYTHON, bash_path


ROOT = Path(__file__).resolve().parents[1]
FINOPS = ROOT / "plugins" / "finops"
INSTALLER = FINOPS / "install-api.sh"
DEPLOY = FINOPS / "deploy" / "deploy.sh"
TASK_RENDERER = FINOPS / "scheduled-tasks" / "render_tasks.py"
AGENT_MANIFEST = FINOPS / "agents" / "finops-investigator.json"
AGENT_ID = "/subscriptions/s/resourceGroups/r/providers/Microsoft.App/agents/a"
TOKEN = "secret-token-value"

needs_bash = pytest.mark.skipif(BASH is None, reason="working bash not available")

PRELUDE = (
    "set -euo pipefail\n"
    'say(){ :; }; ok(){ :; }; warn(){ echo "WARN $*" >&2; }\n'
    'die(){ echo "DIE $*" >&2; exit 1; }\n'
    f'python3(){{ "{bash_path(PYTHON)}" "$@"; }}\n'
    "sleep(){ :; }\n"
)


def _installer():
    return INSTALLER.read_text(encoding="utf-8")


def _deploy():
    return DEPLOY.read_text(encoding="utf-8")


def _between(text, start, end):
    begin = text.index(start)
    return text[begin:text.index(end, begin)]


def _run(tmp_path, body):
    harness = tmp_path / "harness.sh"
    harness.write_text(PRELUDE + body, encoding="utf-8", newline="\n")
    return subprocess.run(
        [BASH, bash_path(harness)], cwd=tmp_path, capture_output=True, text=True, check=False
    )


def _lines(path):
    return path.read_text(encoding="utf-8").split("\n")[:-1] if path.exists() else []


# ---- 1 + 2. The data-plane token and the api() transport -------------------------------

CURL_STUB = (
    "curl(){\n"
    "  printf '%s\\n' \"$*\" >> curl-args.log\n"
    "  local n outcome\n"
    "  n=$(cat calls 2>/dev/null || echo 0); n=$((n + 1)); echo \"$n\" > calls\n"
    "  outcome=$(sed -n \"${n}p\" outcomes)\n"
    "  case \"$outcome\" in\n"
    "    exit*) return \"${outcome#exit}\";;\n"
    "    *) printf 'body-%s\\n%s' \"$n\" \"$outcome\";;\n"
    "  esac\n"
    "}\n"
)


def _run_api(tmp_path, outcomes, call, attempts=3):
    """Run the installer's real token handling and api() against a scripted curl."""
    (tmp_path / "outcomes").write_text(
        "\n".join(outcomes) + "\n", encoding="utf-8", newline="\n"
    )
    section = _between(
        _installer(), 'AUTH_HEADER_FILE="$INSTALL_WORK_DIR/auth-header"', "# az writes the reason"
    )
    result = _run(
        tmp_path,
        'INSTALL_WORK_DIR="$PWD/work"; mkdir -p "$INSTALL_WORK_DIR"\n'
        f"TOKEN={TOKEN}; TOKEN_RESOURCE=https://azuresre.dev; ENDPOINT=https://agent.example\n"
        f"API_CONNECT_TIMEOUT=15; API_MAX_TIME=120; API_GET_ATTEMPTS={attempts}; API_RETRY_SECONDS=0\n"
        + CURL_STUB
        + section
        + f"{call}\n"
        'printf "%s|%s|%s\\n" "$HTTP_CODE" "$RESP_BODY" "${TOKEN-unset}" > result.txt\n',
    )
    return result, _lines(tmp_path / "curl-args.log")


@needs_bash
def test_bearer_token_is_passed_to_curl_in_an_owner_only_file_not_as_an_argument(tmp_path):
    result, calls = _run_api(tmp_path, ["200"], "api GET /api/v2/plugins/installations")

    assert result.returncode == 0, result.stderr
    assert len(calls) == 1
    assert TOKEN not in calls[0] and "Bearer" not in calls[0]
    header_arg = re.search(r"-H (@\S+)", calls[0]).group(1)
    assert header_arg.endswith("/work/auth-header")
    header = tmp_path / "work" / "auth-header"
    assert header.read_text(encoding="utf-8") == f"Authorization: Bearer {TOKEN}\n"
    if os.name != "nt":  # NTFS has no POSIX mode bits to check
        assert header.stat().st_mode & 0o777 == 0o600
    # The shell variable is dropped once the file exists.
    assert _lines(tmp_path / "result.txt") == ["200|body-1|unset"]


def test_token_file_lives_in_the_work_directory_removed_by_the_exit_trap():
    script = _installer()
    assert 'AUTH_HEADER_FILE="$INSTALL_WORK_DIR/auth-header"' in script
    assert 'chmod 600 "$AUTH_HEADER_FILE"' in script
    assert "umask 077" in script
    assert 'trap \'rm -rf -- "$INSTALL_WORK_DIR"\' EXIT' in script
    assert script.index("trap 'rm -rf") < script.index("AUTH_HEADER_FILE=")
    for text in (script, _deploy()):
        for line in text.splitlines():
            if "curl" in line and not line.lstrip().startswith("#"):
                assert "Bearer" not in line and "$TOKEN" not in line, line
        assert '-H "@$AUTH_HEADER_FILE"' in text


@needs_bash
def test_api_sets_timeouts_and_shows_curl_errors(tmp_path):
    result, calls = _run_api(tmp_path, ["200"], "api GET /x")

    assert result.returncode == 0, result.stderr
    assert calls[0].startswith("-sS --connect-timeout 15 --max-time 120 ")
    assert calls[0].endswith(" https://agent.example/x")


@needs_bash
def test_api_retries_a_get_that_fails_in_transit(tmp_path):
    result, calls = _run_api(tmp_path, ["exit7", "exit28", "200"], "api GET /x")

    assert result.returncode == 0, result.stderr
    assert len(calls) == 3
    assert _lines(tmp_path / "result.txt") == ["200|body-3|unset"]
    assert "curl exit 7, attempt 1 of 3" in result.stderr


@needs_bash
def test_api_retries_a_get_that_returns_a_transient_status(tmp_path):
    result, calls = _run_api(tmp_path, ["503", "429", "200"], "api GET /x")

    assert result.returncode == 0, result.stderr
    assert len(calls) == 3
    assert _lines(tmp_path / "result.txt") == ["200|body-3|unset"]

    # When it never recovers the caller still gets the status to report.
    other = tmp_path / "other"
    other.mkdir()
    result, calls = _run_api(other, ["503", "503", "503"], "api GET /x")
    assert result.returncode == 0, result.stderr
    assert len(calls) == 3
    assert _lines(other / "result.txt") == ["503|body-3|unset"]


@needs_bash
def test_api_stops_with_the_method_path_and_curl_exit_code_when_a_get_never_answers(tmp_path):
    result, calls = _run_api(tmp_path, ["exit6", "exit6", "exit6"], "api GET /api/v1/scheduledtasks")

    assert result.returncode == 1
    assert len(calls) == 3
    assert "DIE GET /api/v1/scheduledtasks got no HTTP response" in result.stderr
    assert "curl exit 6, 3 attempt(s)" in result.stderr
    assert not (tmp_path / "result.txt").exists()


@needs_bash
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_api_never_repeats_a_request_that_changes_something(tmp_path, method):
    result, calls = _run_api(tmp_path, ["exit7", "200"], f"api {method} /api/v1/scheduledtasks")

    assert result.returncode == 1
    assert len(calls) == 1
    assert f"DIE {method} /api/v1/scheduledtasks got no HTTP response" in result.stderr
    assert "curl exit 7, 1 attempt(s)" in result.stderr

    # A transient status is handed back to the caller, also without a second request.
    other = tmp_path / "other"
    other.mkdir()
    result, calls = _run_api(other, ["503", "200"], f"api {method} /x")
    assert result.returncode == 0, result.stderr
    assert len(calls) == 1
    assert _lines(other / "result.txt") == ["503|body-1|unset"]


@needs_bash
def test_api_soft_fail_returns_code_000_so_the_caller_can_clean_up(tmp_path):
    result, calls = _run_api(tmp_path, ["exit7"], "API_SOFT_FAIL=1 api POST /x")

    assert result.returncode == 0, result.stderr
    assert len(calls) == 1
    assert _lines(tmp_path / "result.txt") == ["000|no HTTP response (curl exit 7)|unset"]


def _run_deploy_wait(tmp_path, az_stub, curl_code):
    script = _deploy()
    trap = _between(script, 'AUTH_HEADER_FILE=""', "say()")
    wait = _between(script, 'say "Waiting for data-plane access"', "# ---- Phase 2")
    return _run(
        tmp_path,
        'TMPDIR="$PWD"; TOKEN_RESOURCE=https://azuresre.dev; ENDPOINT=https://agent.example\n'
        + az_stub
        + "curl(){\n"
        "  printf '%s\\n' \"$*\" >> curl-args.log\n"
        '  local arg; for arg in "$@"; do case "$arg" in @*) cat "${arg#@}" > seen-header.txt;; esac; done\n'
        f"  printf '%s' {curl_code}\n"
        "}\n"
        + trap
        + wait
        + "ls finops-deploy-auth.* > leftover-before-exit.txt 2>/dev/null || true\n",
    )


@needs_bash
def test_deploy_passes_the_token_in_a_file_and_removes_it(tmp_path):
    result = _run_deploy_wait(tmp_path, f"az(){{ echo {TOKEN}; }}\n", 200)

    assert result.returncode == 0, result.stderr
    calls = _lines(tmp_path / "curl-args.log")
    assert len(calls) == 1
    assert TOKEN not in calls[0] and "Bearer" not in calls[0]
    assert "--connect-timeout" in calls[0] and "--max-time" in calls[0]
    assert re.search(r"-H @\S*finops-deploy-auth\.\S+", calls[0])
    # curl could read the header from the file while the request ran ...
    assert (tmp_path / "seen-header.txt").read_text(encoding="utf-8") == (
        f"Authorization: Bearer {TOKEN}\n"
    )
    # ... and the file is gone as soon as the data plane answered.
    assert _lines(tmp_path / "leftover-before-exit.txt") == []
    assert list(tmp_path.glob("finops-deploy-auth.*")) == []


@needs_bash
def test_deploy_removes_the_token_file_when_it_stops_early(tmp_path):
    result = _run_deploy_wait(tmp_path, "az(){ return 1; }\n", 200)

    assert result.returncode == 1
    assert "DIE Cannot mint a https://azuresre.dev token" in result.stderr
    assert list(tmp_path.glob("finops-deploy-auth.*")) == []
    assert "trap cleanup EXIT" in _deploy()


@needs_bash
def test_clone_wait_reports_a_denied_request_instead_of_a_timeout(tmp_path):
    section = _between(_installer(), 'say "Waiting for repo clone"', "# ---- 3. Install the plugin")
    result = _run(
        tmp_path,
        "MARKETPLACE_NAME=finops-pack\n"
        'api(){ echo "$1 $2" >> calls.log; HTTP_CODE=403; RESP_BODY=\'{"error":"forbidden"}\'; }\n'
        + section,
    )

    assert result.returncode == 1
    assert "denied (HTTP 403)" in result.stderr
    assert "SRE Agent Administrator" in result.stderr
    assert "Timed out" not in result.stderr
    assert len(_lines(tmp_path / "calls.log")) == 1


def _run_rbac(tmp_path, az_stub):
    section = _between(
        _installer(), 'AZ_ERROR_FILE="$INSTALL_WORK_DIR/az-error.txt"', 'say "Agent resource Reader RBAC"'
    )
    return _run(
        tmp_path,
        'INSTALL_WORK_DIR="$PWD/work"; mkdir -p "$INSTALL_WORK_DIR"\n'
        + az_stub
        + section
        + 'ensure_exact_role_assignment principal-1 "Reader" /subscriptions/s\n',
    )


@needs_bash
def test_a_failed_role_assignment_check_shows_what_az_reported(tmp_path):
    result = _run_rbac(
        tmp_path,
        'az(){ echo "ERROR: AuthorizationFailed: no roleAssignments/read over /subscriptions/s" >&2; return 1; }\n',
    )

    assert result.returncode == 1
    assert "DIE Failed to inspect Reader assignment at /subscriptions/s." in result.stderr
    assert "az reported:" in result.stderr
    assert "AuthorizationFailed: no roleAssignments/read" in result.stderr


@needs_bash
def test_a_failed_role_assignment_create_shows_what_az_reported(tmp_path):
    result = _run_rbac(
        tmp_path,
        "az(){\n"
        '  case "$3" in\n'
        "    list) echo '[]';;\n"
        '    create) echo "ERROR: The client does not have roleAssignments/write" >&2; return 3;;\n'
        "  esac\n"
        "}\n",
    )

    assert result.returncode == 1
    assert "The client does not have roleAssignments/write" in result.stderr
    assert "DIE Failed to create/verify Reader at exactly /subscriptions/s (az exit 3)." in result.stderr


# ---- 3. Auto-update opt-out --------------------------------------------------------------

def _direct_install_body(tmp_path, auto_update, pat=""):
    match = re.search(r'python3 - "\$direct_body" <<\'PY\'\n(.*?)\nPY', _installer(), flags=re.DOTALL)
    assert match
    target = tmp_path / "install-direct.json"
    subprocess.run(
        [PYTHON, "-c", match.group(1), str(target)],
        env={
            **os.environ,
            "REPO_SLUG": "contoso/finops-fork",
            "PLUGIN_PATH": "plugins/finops",
            "GITHUB_PAT": pat,
            "PLUGIN_AUTO_UPDATE": auto_update,
        },
        check=True,
    )
    return json.loads(target.read_text(encoding="utf-8"))


def test_plugin_auto_update_can_be_turned_off(tmp_path):
    assert _direct_install_body(tmp_path, "1") == {
        "sourceUrl": "https://github.com/contoso/finops-fork",
        "pathInRepo": "plugins/finops",
        "autoUpdate": True,
    }
    body = _direct_install_body(tmp_path, "0", pat="pat-value")
    assert body["autoUpdate"] is False
    assert body["credentials"] == {"authMethod": "pat", "pat": "pat-value"}

    script = _installer()
    assert 'PLUGIN_AUTO_UPDATE="${PLUGIN_AUTO_UPDATE:-1}"' in script
    assert '"autoUpdate": True' not in script
    deploy = _deploy()
    assert 'PLUGIN_AUTO_UPDATE="${PLUGIN_AUTO_UPDATE:-1}"' in deploy
    assert 'PLUGIN_AUTO_UPDATE="$PLUGIN_AUTO_UPDATE" \\' in deploy
    for doc in (ROOT / "README.md", FINOPS / "README.md", ROOT / "docs" / "ONBOARDING.md"):
        text = doc.read_text(encoding="utf-8")
        assert "PLUGIN_AUTO_UPDATE=0" in text, doc
        assert "fork" in text


@needs_bash
@pytest.mark.parametrize(
    "value, source, code, expected",
    [
        ("1", "direct", 0, "1 on"),
        ("yes", "direct", 0, "1 on"),
        ("0", "direct", 0, "0 off"),
        ("false", "marketplace", 0, "0 off"),
        ("maybe", "direct", 1, "PLUGIN_AUTO_UPDATE must be 1"),
        ("", "direct", 1, "PLUGIN_AUTO_UPDATE must be 1"),
    ],
)
def test_plugin_auto_update_is_validated(tmp_path, value, source, code, expected):
    section = _between(
        _installer(), 'case "$PLUGIN_AUTO_UPDATE" in', 'case "$RESET_TASK_SETTINGS" in'
    )
    result = _run(
        tmp_path,
        f'PLUGIN_AUTO_UPDATE="{value}"; PLUGIN_SOURCE={source}\n'
        + section
        + 'echo "$PLUGIN_AUTO_UPDATE $AUTO_UPDATE_LABEL"\n',
    )

    assert result.returncode == code
    assert expected in (result.stdout if code == 0 else result.stderr)
    if value == "false":  # it has no effect outside direct installs, and says so
        assert "has no effect with PLUGIN_SOURCE=marketplace" in result.stderr


# ---- 4. "Created Paused" must not fail open ----------------------------------------------

def _run_new_task(tmp_path, pause_codes, delete_code="204", created='{"taskId":"new-id"}'):
    section = _between(_installer(), "TASK_SUMMARY=()", "task_index=0")
    (tmp_path / "pause-codes").write_text(
        "\n".join(pause_codes) + "\n", encoding="utf-8", newline="\n"
    )
    result = _run(
        tmp_path,
        "TASK_AGENT_NAME=finops-investigator; ENABLE_TASKS=0; API_RETRY_SECONDS=0\n"
        "api(){\n"
        '  echo "$1 $2 soft=${API_SOFT_FAIL:-0}" >> calls.log\n'
        '  case "$1 $2" in\n'
        '    "POST /api/v1/scheduledtasks/new-id/pause")\n'
        "      local n; n=$(cat pauses 2>/dev/null || echo 0); n=$((n + 1)); echo \"$n\" > pauses\n"
        '      HTTP_CODE=$(sed -n "${n}p" pause-codes); RESP_BODY=busy;;\n'
        f'    "DELETE /api/v1/scheduledtasks/new-id") HTTP_CODE={delete_code}; RESP_BODY=nope;;\n'
        f"    *) HTTP_CODE=200; RESP_BODY='{created}';;\n"
        "  esac\n"
        "}\n"
        + section
        + 'upsert_task body.json "FinOps: T" finops-investigator "0 9 * * 1" "" "" ""\n'
        'printf "%s\\n" "${TASK_SUMMARY[0]##*$\'\\t\'}" > state.txt\n',
    )
    return result, _lines(tmp_path / "calls.log")


CREATE = "POST /api/v1/scheduledtasks soft=0"
PAUSE = "POST /api/v1/scheduledtasks/new-id/pause soft=1"
DELETE = "DELETE /api/v1/scheduledtasks/new-id soft=1"


@needs_bash
def test_pause_of_a_new_task_is_retried(tmp_path):
    result, calls = _run_new_task(tmp_path, ["503", "000", "200"])

    assert result.returncode == 0, result.stderr
    assert calls == [CREATE, PAUSE, PAUSE, PAUSE]
    assert _lines(tmp_path / "state.txt") == ["Paused"]


@needs_bash
def test_a_new_task_that_cannot_be_paused_is_deleted_not_left_active(tmp_path):
    result, calls = _run_new_task(tmp_path, ["503", "503", "503"], delete_code="204")

    assert result.returncode == 1
    assert calls == [CREATE, PAUSE, PAUSE, PAUSE, DELETE]
    assert "Could not pause the new scheduled task 'FinOps: T' after 3 attempts (HTTP 503" in result.stderr
    assert "The task was removed again" in result.stderr
    assert not (tmp_path / "state.txt").exists()


@needs_bash
def test_a_new_task_that_can_be_neither_paused_nor_deleted_is_named_as_active(tmp_path):
    # 000 is what api reports when the request got no HTTP response at all.
    result, calls = _run_new_task(tmp_path, ["000", "000", "000"], delete_code="500")

    assert result.returncode == 1
    assert calls == [CREATE, PAUSE, PAUSE, PAUSE, DELETE]
    assert "could not remove it either (HTTP 500" in result.stderr
    assert "Task 'FinOps: T' (id new-id) is ACTIVE" in result.stderr
    assert "pause or delete it now in the SRE Agent portal" in result.stderr


@needs_bash
def test_a_new_task_without_an_id_is_named_as_active(tmp_path):
    result, calls = _run_new_task(tmp_path, ["200"], created="{}")

    assert result.returncode == 1
    assert calls == [CREATE]
    assert "Task 'FinOps: T' is ACTIVE" in result.stderr


# ---- 5. A re-run keeps what is installed -------------------------------------------------

SETTING_VARIABLES = ("ALERT_EMAIL", "GITHUB_REPO", "MODEL_TIER", "TASK_IDS", "RESET_TASK_SETTINGS")


def _renderer(monkeypatch):
    spec = importlib.util.spec_from_file_location("finops_task_renderer_hardening", TASK_RENDERER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("AGENT_RESOURCE_ID", AGENT_ID)
    monkeypatch.setenv("TASK_AGENT_NAME", "finops-investigator")
    _clear(module, monkeypatch)
    return module


def _clear(module, monkeypatch):
    for name in SETTING_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for task in module.load_manifest():
        for key in ("nameEnv", "cronEnv", "modelEnv", "reportNameEnv"):
            monkeypatch.delenv(task[key], raising=False)


def _installed(module, monkeypatch, task_ids, **environment):
    """The service's task list after an install made with `environment`."""
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("TASK_IDS", task_ids)
    listed = [
        {"id": f"task-{index}", "status": "Active", **payload}
        for index, payload in enumerate(module.render_api_payloads())
    ]
    _clear(module, monkeypatch)
    return listed


def _plan(module, monkeypatch, tmp_path, existing, task_ids):
    monkeypatch.setenv("TASK_IDS", task_ids)
    source = tmp_path / "existing.json"
    source.write_text(json.dumps({"value": existing}), encoding="utf-8")
    plan = tmp_path / "plan"
    module.write_install_plan(source, plan)
    bodies = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(plan.glob("task-*.json"), key=lambda p: int(p.stem.split("-")[1]))
    ]
    return plan, bodies


def test_rerun_without_variables_keeps_schedule_tier_email_and_repository(
    tmp_path, monkeypatch, capsys
):
    module = _renderer(monkeypatch)
    ids = "cost-anomaly,monthly-finops-review"
    existing = _installed(
        module,
        monkeypatch,
        ids,
        CRON="0 6 * * 5",
        MONTHLY_REVIEW_CRON="0 7 2 * *",
        MODEL_TIER="Fast",
        ALERT_EMAIL="finops@contoso.com",
        GITHUB_REPO="contoso/platform",
    )
    assert existing[0]["cronExpression"] == "0 6 * * 5"

    _, bodies = _plan(module, monkeypatch, tmp_path, existing, ids)

    anomaly, monthly = bodies
    for before, after in zip(existing, bodies):
        assert after == {k: v for k, v in before.items() if k not in ("id", "status")}
    assert anomaly["cronExpression"] == "0 6 * * 5"
    assert anomaly["modelTier"] == "Fast"
    assert "email `finops@contoso.com` with subject" in anomaly["agentPrompt"]
    assert "merged PRs from `contoso/platform`" in anomaly["agentPrompt"]
    assert "Email `finops@contoso.com` with subject" in monthly["agentPrompt"]
    assert monthly["cronExpression"] == "0 7 2 * *"

    shown = capsys.readouterr().out
    name = existing[0]["name"]
    assert f"  = {name}: kept schedule '0 6 * * 5' (CRON not set; pack default is '0 14 * * *')" in shown
    assert f"  = {name}: kept model tier 'Fast'" in shown
    assert f"  = {name}: kept email recipient 'finops@contoso.com' (ALERT_EMAIL not set)" in shown
    assert f"  = {name}: kept GitHub repository 'contoso/platform' (GITHUB_REPO not set)" in shown
    assert f"  = {existing[1]['name']}: kept email recipient 'finops@contoso.com'" in shown
    assert "  ! " not in shown


def test_rerun_with_a_variable_set_applies_it(tmp_path, monkeypatch, capsys):
    module = _renderer(monkeypatch)
    existing = _installed(
        module, monkeypatch, "cost-anomaly", CRON="0 6 * * 5", MODEL_TIER="Fast",
        ALERT_EMAIL="old@contoso.com", GITHUB_REPO="contoso/old",
    )
    monkeypatch.setenv("CRON", "0 8 * * *")
    monkeypatch.setenv("ANOMALY_MODEL_TIER", "ReasoningHeavy")
    monkeypatch.setenv("ALERT_EMAIL", "new@contoso.com")
    monkeypatch.setenv("GITHUB_REPO", "contoso/new")

    _, (body,) = _plan(module, monkeypatch, tmp_path, existing, "cost-anomaly")

    assert body["cronExpression"] == "0 8 * * *"
    assert body["modelTier"] == "ReasoningHeavy"
    assert "new@contoso.com" in body["agentPrompt"] and "old@contoso.com" not in body["agentPrompt"]
    assert "contoso/new" in body["agentPrompt"] and "contoso/old" not in body["agentPrompt"]
    assert capsys.readouterr().out == ""


def test_global_model_tier_applies_to_installed_tasks(tmp_path, monkeypatch):
    module = _renderer(monkeypatch)
    existing = _installed(module, monkeypatch, "cost-overview-report", MODEL_TIER="Fast")
    monkeypatch.setenv("MODEL_TIER", "Balanced")

    _, (body,) = _plan(module, monkeypatch, tmp_path, existing, "cost-overview-report")

    assert body["modelTier"] == "Balanced"


def test_reset_task_settings_applies_pack_defaults(tmp_path, monkeypatch, capsys):
    module = _renderer(monkeypatch)
    existing = _installed(
        module, monkeypatch, "cost-anomaly", CRON="0 6 * * 5", MODEL_TIER="Fast",
        ALERT_EMAIL="finops@contoso.com", GITHUB_REPO="contoso/platform",
    )
    monkeypatch.setenv("RESET_TASK_SETTINGS", "1")

    _, (body,) = _plan(module, monkeypatch, tmp_path, existing, "cost-anomaly")

    assert body["cronExpression"] == "0 14 * * *"
    assert body["modelTier"] == "ReasoningHeavy"
    assert "finops@contoso.com" not in body["agentPrompt"]
    assert "do not send email" in body["agentPrompt"]
    assert "GitHub correlation is disabled" in body["agentPrompt"]
    shown = capsys.readouterr().out
    assert "RESET_TASK_SETTINGS=1" in shown
    assert "kept" not in shown
    script = _installer()
    assert 'RESET_TASK_SETTINGS="${RESET_TASK_SETTINGS:-0}"' in script
    assert re.search(r"^export .*\bRESET_TASK_SETTINGS\b", script, flags=re.MULTILINE)


def test_rerun_warns_before_changing_a_value_it_cannot_read_back(tmp_path, monkeypatch, capsys):
    module = _renderer(monkeypatch)
    name = "FinOps: Cost Anomaly Detection (Daily)"
    # The service returned the task without schedule, tier or instructions, or someone
    # rewrote the instructions in the portal: nothing can be recovered, so say what changes.
    for existing in (
        [{"id": "t1", "name": name, "agent": "finops-investigator", "status": "Active"}],
        [{"id": "t1", "name": name, "agent": "finops-investigator", "status": "Active",
          "agentPrompt": "Check costs and mail the team."}],
    ):
        _, (body,) = _plan(module, monkeypatch, tmp_path, existing, "cost-anomaly")

        assert body["cronExpression"] == "0 14 * * *"
        shown = capsys.readouterr().out
        assert f"  ! {name}: the installed schedule could not be read, so it is set to the pack default '0 14 * * *' (set CRON to choose another)" in shown
        assert f"  ! {name}: the installed model tier could not be read, so it is set to the pack default 'ReasoningHeavy' (set ANOMALY_MODEL_TIER to choose another)" in shown
        assert f"  ! {name}: no email recipient could be read from the installed task, so this task will NOT send email after this run (set ALERT_EMAIL to keep email delivery)" in shown
        assert f"  ! {name}: no GitHub repository could be read from the installed task, so GitHub correlation is OFF after this run (set GITHUB_REPO to keep it)" in shown


def test_rerun_is_quiet_for_defaults_new_tasks_and_delivery_that_was_already_off(
    tmp_path, monkeypatch, capsys
):
    module = _renderer(monkeypatch)
    ids = "cost-anomaly,cost-overview-report"
    existing = _installed(module, monkeypatch, ids)  # installed with no variables at all

    _, bodies = _plan(module, monkeypatch, tmp_path, existing, ids)
    assert capsys.readouterr().out == ""
    assert [body["cronExpression"] for body in bodies] == ["0 14 * * *", "30 14 * * *"]

    _, bodies = _plan(module, monkeypatch, tmp_path, [], ids)  # nothing installed yet
    assert capsys.readouterr().out == ""
    assert {body["modelTier"] for body in bodies} == {"ReasoningHeavy"}


@pytest.mark.parametrize(
    "field, value",
    [
        ("cronExpression", "0 6 * * 5; rm -rf /"),
        ("cronExpression", "0 6 * *"),
        ("modelTier", "Fast tier"),
        ("agentPrompt", "email `not-an-address` with subject x; merged PRs from `no slash`."),
    ],
)
def test_values_read_back_from_the_service_are_validated(tmp_path, monkeypatch, capsys, field, value):
    module = _renderer(monkeypatch)
    existing = _installed(
        module, monkeypatch, "cost-anomaly", ALERT_EMAIL="finops@contoso.com",
        GITHUB_REPO="contoso/platform",
    )
    existing[0][field] = value

    _, (body,) = _plan(module, monkeypatch, tmp_path, existing, "cost-anomaly")

    assert value not in json.dumps(body)
    assert "not-an-address" not in body["agentPrompt"] and "no slash" not in body["agentPrompt"]
    assert "  ! " in capsys.readouterr().out


def test_retired_task_is_deleted_only_when_its_replacement_is_installed(
    tmp_path, monkeypatch, capsys
):
    module = _renderer(monkeypatch)
    retired = {
        "id": "retired-1",
        "name": "FinOps: Rightsizing Review (Weekly)",
        "agent": "finops-investigator",
        "status": "Active",
    }

    plan, _ = _plan(module, monkeypatch, tmp_path, [retired], "cost-optimization-report")

    assert (plan / "retired-plan.tsv").read_text(encoding="utf-8") == ""
    expected = json.loads((plan / "expected-tasks.json").read_text(encoding="utf-8"))
    assert expected["retiredNames"] == []
    shown = capsys.readouterr().out
    assert "Leaving retired task 'FinOps: Rightsizing Review (Weekly)' in place" in shown
    assert "'rightsizing-savings-report' is not in TASK_IDS" in shown
    # Verification must accept the retired task that was deliberately left.
    after = tmp_path / "after.json"
    after.write_text(
        json.dumps({"value": [retired, {"id": "t", **expected["tasks"][0]}]}), encoding="utf-8"
    )
    assert module.verify_install(after, plan / "expected-tasks.json") == 0

    for selection in ("rightsizing-savings-report,cost-optimization-report", "all"):
        other = tmp_path / selection.replace(",", "_")
        other.mkdir()
        plan, _ = _plan(module, monkeypatch, other, [retired], selection)
        assert (plan / "retired-plan.tsv").read_text(encoding="utf-8") == (
            "retired-1\x1fFinOps: Rightsizing Review (Weekly)\n"
        )
        expected = json.loads((plan / "expected-tasks.json").read_text(encoding="utf-8"))
        assert expected["retiredNames"] == ["FinOps: Rightsizing Review (Weekly)"]
        assert "Leaving retired task" not in capsys.readouterr().out


def _agent_body(tmp_path, existing=None, connectors="", mcp_tools=""):
    match = re.search(r'python3 - "\$agent_body" <<\'PY\'\n(.*?)\nPY', _installer(), flags=re.DOTALL)
    assert match
    target = tmp_path / "agent-body.json"
    existing_path = ""
    if existing is not None:
        path = tmp_path / "agent-existing.json"
        path.write_text(existing if isinstance(existing, str) else json.dumps(existing), encoding="utf-8")
        existing_path = str(path)
    result = subprocess.run(
        [PYTHON, "-c", match.group(1), str(target)],
        env={
            **os.environ,
            "FINOPS_AGENT_MANIFEST": str(AGENT_MANIFEST),
            "FINOPS_AGENT_NAME": "finops-investigator",
            "FINOPS_MCP_TOOLS": mcp_tools,
            "FINOPS_CONNECTORS": connectors,
            "FINOPS_PYTHON_TOOL": "ExecutePythonCode",
            "FINOPS_EXISTING_AGENT": existing_path,
            "AGENT_RESOURCE_ID": AGENT_ID,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    body = json.loads(target.read_text(encoding="utf-8")) if target.exists() else None
    return result, body


CORE_TOOLS = ["RunAzCliReadCommands", "ExecutePythonCode", "ListReports", "GetReport", "SaveReport"]


@pytest.mark.parametrize("holder", ["properties", "spec", None])
def test_agent_update_keeps_connectors_and_mcp_tools_already_installed(tmp_path, holder):
    installed = {
        "connectors": ["outlook", "teams"],
        "mcpTools": ["github_list_commits"],
        "tools": CORE_TOOLS + ["RunAzCliWriteCommands"],
    }
    existing = {"name": "finops-investigator", **({holder: installed} if holder else installed)}

    result, body = _agent_body(tmp_path, existing, connectors="teams,servicenow")

    assert result.returncode == 0, result.stderr
    properties = body["properties"]
    assert properties["connectors"] == ["teams", "servicenow", "outlook"]
    assert properties["mcpTools"] == ["github_list_commits"]
    # Only connectors and MCP tools are carried over: the core tool list stays fixed and
    # read-only whatever the installed agent holds.
    assert properties["tools"] == CORE_TOOLS
    assert "kept installed connectors: outlook" in result.stderr
    assert "kept installed mcpTools: github_list_commits" in result.stderr


def test_agent_update_without_an_installed_agent_uses_the_manifest_and_variables(tmp_path):
    result, body = _agent_body(tmp_path, None, connectors="outlook", mcp_tools="a,b")

    assert result.returncode == 0, result.stderr
    assert body["properties"]["connectors"] == ["outlook"]
    assert body["properties"]["mcpTools"] == ["a", "b"]
    assert result.stderr == ""


def test_agent_update_stops_when_the_installed_agent_cannot_be_parsed(tmp_path):
    result, body = _agent_body(tmp_path, "<html>gateway error</html>")

    assert result.returncode != 0
    assert body is None
    assert "Could not parse the installed agent definition" in result.stderr


def test_installed_agent_is_read_before_the_definition_is_replaced():
    script = _installer()
    read = script.index('api GET "/api/v2/extendedAgent/agents/${FINOPS_AGENT_NAME}"')
    build = script.index('python3 - "$agent_body"')
    put = script.index('api PUT "/api/v2/extendedAgent/agents/${FINOPS_AGENT_NAME}?dryRun=true"')
    assert read < build < put
    assert 'FINOPS_EXISTING_AGENT="$existing_agent"' in script[read:build]
    assert "Could not read the installed agent" in script[read:build]


def test_rerun_behaviour_is_documented():
    onboarding = (ROOT / "docs" / "ONBOARDING.md").read_text(encoding="utf-8")
    update = _between(onboarding, "## Updating an existing deployment", "## Uninstall")
    for phrase in (
        "RESET_TASK_SETTINGS=1",
        "Email recipient, GitHub repository",
        "Task instructions (the prompt)",
        "Subagent connectors and MCP tools",
        "rightsizing-savings-report",
        "deletes the task",
    ):
        assert phrase in update, phrase
    plugin_readme = (FINOPS / "README.md").read_text(encoding="utf-8")
    assert "#### Re-running the installer" in plugin_readme
    assert "RESET_TASK_SETTINGS=0" in plugin_readme


# ---- 6-8. What the documents tell a reviewer ----------------------------------------------

def test_installer_header_lists_the_reader_assignment_it_always_makes():
    header = _installer().split("set -euo pipefail", 1)[0]
    assert "Assign Reader on the agent ARM resource" in header
    assert "az role assignment create" in header
    assert "No write role." in header
    assert "It performs four control-plane operations" not in header


def test_private_fork_guidance_asks_for_a_single_repository_read_only_token():
    for doc in (ROOT / "README.md", FINOPS / "README.md", ROOT / "docs" / "ONBOARDING.md", INSTALLER):
        text = doc.read_text(encoding="utf-8")
        assert "gh auth token" not in text, doc
        lowered = text.lower()
        assert "fine-grained" in lowered, doc
        assert "read-only" in lowered, doc
        assert "stores it" in lowered or "stores that pat" in lowered or "stored it" in lowered, doc


def test_onboarding_documents_how_to_uninstall():
    onboarding = (ROOT / "docs" / "ONBOARDING.md").read_text(encoding="utf-8")
    uninstall = _between(onboarding, "## Uninstall", "## Troubleshooting")
    for phrase in (
        "Scheduled tasks",
        "finops-investigator",
        "uninstall the `finops` plugin",
        "revoke that token in GitHub",
        '"Reader" "Monitoring Reader" "Log Analytics Reader" "Cost Management Reader"',
        "--scope /providers/Microsoft.Capacity",
        "--scope /providers/Microsoft.BillingBenefits",
        "not\ndeleted with the resource group",
        "RoleAssignmentUpdateNotPermitted",
        "az role assignment delete --ids",
        "az group delete",
    ):
        assert phrase in uninstall.replace("\r\n", "\n"), phrase
    # Documentation only: neither script deletes a role assignment or a resource group.
    for script in (_installer(), _deploy()):
        assert "role assignment delete" not in script
        assert "az group delete" not in script
    assert "docs/ONBOARDING.md#uninstall" in (ROOT / "README.md").read_text(encoding="utf-8")
