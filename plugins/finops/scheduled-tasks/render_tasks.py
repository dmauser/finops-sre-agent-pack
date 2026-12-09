#!/usr/bin/env python3
"""Render FinOps scheduled-task API payloads and checked-in YAML references."""

import argparse
import base64
import json
import os
from pathlib import Path
import re
import sys
import textwrap


ROOT = Path(__file__).resolve().parent
MANIFEST = ROOT / "task-manifest.json"
SCOPE_PROMPT = ROOT / "prompts" / "_managed-scope.txt"
EXPECTED_IDS = {
    "cost-anomaly",
    "cost-overview-report",
    "rightsizing-savings-report",
    "budget-status-report",
    "cost-optimization-report",
    "ai-spend-report",
    "sre-agent-spend-report",
    "cost-vs-reliability-report",
    "cost-allocation-report",
    "waste-finder-report",
    "commitment-report",
    "monthly-finops-review",
    "executive-value-report",
}
EXPECTED_RETIRED_IDS = {"rightsizing-review"}
# A retired task is deleted only when the task that replaced it is being installed.
RETIRED_SUCCESSORS = {"rightsizing-review": "rightsizing-savings-report"}
_TEMPLATE_TOKEN = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+[.][A-Za-z]{2,}")
_REPO = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")
_CRON = re.compile(r"[0-9A-Za-z*/,?#-]+(?: [0-9A-Za-z*/,?#-]+){4,5}")
_MODEL_TIER = re.compile(r"[A-Za-z0-9._-]+")
# The exact wording render_task writes, used to read a recipient or repository back
# from an installed task so a re-run without ALERT_EMAIL / GITHUB_REPO keeps it.
_PROMPT_EMAIL = re.compile(r"[Ee]mail `([^`\s]+)` with subject")
_PROMPT_REPO = re.compile(r"commits plus merged PRs from `([^`\s]+)`")
_PROMPT_NO_EMAIL = "ALERT_EMAIL was not set at installation time"
_PROMPT_NO_REPO = "GITHUB_REPO was not set at installation time"
_DEFAULT_MODEL_TIER = "ReasoningHeavy"


def _load_manifest_data():
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    tasks = data.get("tasks")
    retired = data.get("retiredTasks")
    if (
        data.get("schemaVersion") != 1
        or not isinstance(tasks, list)
        or not isinstance(retired, list)
    ):
        raise ValueError("Unsupported or malformed task manifest")
    ids = {task.get("id") for task in tasks}
    retired_ids = {task.get("id") for task in retired}
    if len(tasks) != len(EXPECTED_IDS) or ids != EXPECTED_IDS:
        raise ValueError("Task manifest must define the canonical thirteen task IDs")
    if len(retired) != 1 or retired_ids != EXPECTED_RETIRED_IDS:
        raise ValueError("Task manifest must define the retired rightsizing review task")
    if ids & retired_ids:
        raise ValueError("Active and retired task IDs must not overlap")
    for task in tasks:
        prompt_path = ROOT / task["prompt"]
        if not prompt_path.is_file():
            raise ValueError(f"Missing prompt asset: {prompt_path}")
    return tasks, retired


def load_manifest():
    return _load_manifest_data()[0]


def load_retired_tasks():
    return _load_manifest_data()[1]


def _env(name, default):
    value = os.environ.get(name)
    return default if value in (None, "") else value


def _plain_value(name, value):
    if not value or any(ord(char) < 32 for char in value):
        raise ValueError(f"{name} must be nonempty and contain no control characters")
    return value


def _optional_plain_value(name, value):
    if value in (None, ""):
        return ""
    return _plain_value(name, str(value))


def _task_list(data):
    tasks = data if isinstance(data, list) else data.get("value", [])
    if not isinstance(tasks, list) or any(not isinstance(task, dict) for task in tasks):
        raise ValueError("Scheduled-task list response must contain task objects")
    return tasks


def _api_id(value):
    value = _optional_plain_value("scheduled task id", value)
    if value and any(
        char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
        for char in value
    ):
        raise ValueError("Scheduled task id contains unsupported characters")
    return value


def _special_values(reference, alert_email=None, github_repo=None):
    if reference:
        return {
            "AGENT_RESOURCE_ID": "__AGENT_RESOURCE_ID__",
            "ANOMALY_CORRELATION": (
                "Correlate each anomaly only within its effective scope to deployments and "
                "Activity Log writes; when `__GITHUB_REPO__` is configured, also correlate "
                "commits and merged PRs from that repository."
            ),
            "ANOMALY_DELIVERY": (
                "if `__ALERT_EMAIL__` is configured, email it with subject "
                "`Cost anomaly detected — <date>` and High importance; otherwise return it "
                "only in the scheduled-task result."
            ),
            "RIGHTSIZE_DELIVERY": (
                "if `__ALERT_EMAIL__` is configured, email it with subject "
                "`Weekly rightsizing review — <date>` and Normal importance; otherwise "
                "return it only in the scheduled-task result."
            ),
            "MONTHLY_REVIEW_DELIVERY": (
                "If `__ALERT_EMAIL__` is configured, email the review with subject "
                "`Monthly FinOps review — <month>` and Normal importance; otherwise return it "
                "only in the scheduled-task result."
            ),
            "EXEC_VALUE_DELIVERY": (
                "If `__ALERT_EMAIL__` is configured, email the summary with subject "
                "`Quarterly FinOps executive value — <quarter>` and Normal importance; otherwise "
                "return it only in the scheduled-task result."
            ),
        }

    if github_repo is None:
        github_repo = os.environ.get("GITHUB_REPO", "")
    if alert_email is None:
        alert_email = os.environ.get("ALERT_EMAIL", "")
    correlation = (
        "Correlate each anomaly only within its effective scope to deployments, Activity "
        f"Log writes, and commits plus merged PRs from `{github_repo}`."
        if github_repo
        else "Correlate each anomaly only within its effective scope to deployments and "
        "Activity Log writes. GitHub correlation is disabled because GITHUB_REPO was not "
        "set at installation time."
    )
    anomaly_delivery = (
        f"email `{alert_email}` with subject `Cost anomaly detected — <date>` and High importance."
        if alert_email
        else "do not send email; ALERT_EMAIL was not set at installation time, so return it "
        "only in the scheduled-task result."
    )
    rightsizing_delivery = (
        f"email `{alert_email}` with subject `Weekly rightsizing review — <date>` and Normal importance."
        if alert_email
        else "do not send email; ALERT_EMAIL was not set at installation time, so return it "
        "only in the scheduled-task result."
    )
    monthly_delivery = (
        f"Email `{alert_email}` with subject `Monthly FinOps review — <month>` and Normal importance."
        if alert_email
        else "Do not send email; ALERT_EMAIL was not set at installation time, so return it "
        "only in the scheduled-task result."
    )
    exec_delivery = (
        f"Email `{alert_email}` with subject `Quarterly FinOps executive value — <quarter>` and "
        "Normal importance."
        if alert_email
        else "Do not send email; ALERT_EMAIL was not set at installation time, so return it "
        "only in the scheduled-task result."
    )
    return {
        "AGENT_RESOURCE_ID": os.environ["AGENT_RESOURCE_ID"],
        "ANOMALY_CORRELATION": correlation,
        "ANOMALY_DELIVERY": anomaly_delivery,
        "RIGHTSIZE_DELIVERY": rightsizing_delivery,
        "MONTHLY_REVIEW_DELIVERY": monthly_delivery,
        "EXEC_VALUE_DELIVERY": exec_delivery,
    }


def _substitute(text, values):
    source_tokens = set(_TEMPLATE_TOKEN.findall(text))
    without_tokens = _TEMPLATE_TOKEN.sub("", text)
    if "{{" in without_tokens or "}}" in without_tokens:
        raise ValueError("Malformed prompt placeholder in source template")
    unknown = source_tokens - values.keys()
    if unknown:
        raise ValueError(
            "Unresolved prompt variables: " + ", ".join(sorted(unknown))
        )
    for key in source_tokens:
        text = text.replace("{{" + key + "}}", values[key])
    return text.strip()


def _env_is_set(name):
    return os.environ.get(name) not in (None, "")


def _task_name(task, reference=False):
    return _plain_value(
        task["nameEnv"],
        task["defaultName"]
        if reference
        else _env(task["nameEnv"], task["defaultName"]),
    )


def _first_text(item, keys):
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _template_tokens(task):
    return set(_TEMPLATE_TOKEN.findall((ROOT / task["prompt"]).read_text(encoding="utf-8")))


def reset_task_settings():
    return os.environ.get("RESET_TASK_SETTINGS", "") in ("1", "true", "TRUE", "True", "yes")


def existing_overrides(task, current):
    """Settings to carry over from an installed task whose variables are not set now.

    Returns (overrides, kept, warnings). A re-run without the original environment must
    not silently move a schedule, change a model tier, or turn off email: a value that
    can be read back from the installed task is kept, and a value that cannot be read is
    reported in `warnings` together with what it becomes.
    """
    overrides, kept, warnings = {}, [], []
    if not current or reset_task_settings():
        return overrides, kept, warnings

    if not _env_is_set(task["cronEnv"]):
        cron = _first_text(current, ("cronExpression", "cron", "schedule"))
        if cron and _CRON.fullmatch(cron):
            overrides["cron"] = cron
            if cron != task["defaultCron"]:
                kept.append(
                    f"kept schedule '{cron}' ({task['cronEnv']} not set; "
                    f"pack default is '{task['defaultCron']}')"
                )
        else:
            warnings.append(
                "the installed schedule could not be read, so it is set to the pack "
                f"default '{task['defaultCron']}' (set {task['cronEnv']} to choose another)"
            )

    if not _env_is_set(task["modelEnv"]) and not _env_is_set("MODEL_TIER"):
        tier = _first_text(current, ("modelTier",))
        if tier and _MODEL_TIER.fullmatch(tier):
            overrides["modelTier"] = tier
            if tier != _DEFAULT_MODEL_TIER:
                kept.append(
                    f"kept model tier '{tier}' ({task['modelEnv']} and MODEL_TIER not set; "
                    f"pack default is '{_DEFAULT_MODEL_TIER}')"
                )
        else:
            warnings.append(
                "the installed model tier could not be read, so it is set to the pack "
                f"default '{_DEFAULT_MODEL_TIER}' (set {task['modelEnv']} to choose another)"
            )

    tokens = _template_tokens(task)
    prompt = _first_text(current, ("agentPrompt", "prompt", "instructions"))
    if any(token.endswith("_DELIVERY") for token in tokens) and not _env_is_set("ALERT_EMAIL"):
        match = _PROMPT_EMAIL.search(prompt)
        if match and _EMAIL.fullmatch(match.group(1)):
            overrides["alertEmail"] = match.group(1)
            kept.append(f"kept email recipient '{match.group(1)}' (ALERT_EMAIL not set)")
        elif _PROMPT_NO_EMAIL not in prompt:
            warnings.append(
                "no email recipient could be read from the installed task, so this task "
                "will NOT send email after this run (set ALERT_EMAIL to keep email delivery)"
            )
    if "ANOMALY_CORRELATION" in tokens and not _env_is_set("GITHUB_REPO"):
        match = _PROMPT_REPO.search(prompt)
        if match and _REPO.fullmatch(match.group(1)):
            overrides["githubRepo"] = match.group(1)
            kept.append(f"kept GitHub repository '{match.group(1)}' (GITHUB_REPO not set)")
        elif _PROMPT_NO_REPO not in prompt:
            warnings.append(
                "no GitHub repository could be read from the installed task, so GitHub "
                "correlation is OFF after this run (set GITHUB_REPO to keep it)"
            )
    return overrides, kept, warnings


def render_task(task, reference=False, overrides=None):
    overrides = overrides or {}
    values = _special_values(
        reference,
        alert_email=overrides.get("alertEmail"),
        github_repo=overrides.get("githubRepo"),
    )
    if task.get("reportNameEnv"):
        values["REPORT_NAME"] = _plain_value(
            task["reportNameEnv"],
            task["defaultReportName"]
            if reference
            else _env(task["reportNameEnv"], task["defaultReportName"]),
        )
    scope = _substitute(SCOPE_PROMPT.read_text(encoding="utf-8"), values)
    prompt = _substitute((ROOT / task["prompt"]).read_text(encoding="utf-8"), values)
    model_default = overrides.get("modelTier") or _env("MODEL_TIER", _DEFAULT_MODEL_TIER)
    name = _task_name(task, reference)
    cron = _plain_value(
        task["cronEnv"],
        f"__{task['cronEnv']}__"
        if reference
        else _env(task["cronEnv"], overrides.get("cron") or task["defaultCron"]),
    )
    agent = _plain_value(
        "TASK_AGENT_NAME",
        "__AGENT_NAME__" if reference else os.environ["TASK_AGENT_NAME"],
    )
    model = _plain_value(
        task["modelEnv"],
        _DEFAULT_MODEL_TIER
        if reference
        else _env(task["modelEnv"], model_default),
    )
    if not reference and any(
        char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-"
        for char in model
    ):
        raise ValueError(f"{task['modelEnv']} contains unsupported characters")
    return {
        "id": task["id"],
        "yaml": task["yaml"],
        "tags": task["tags"],
        "name": name,
        "description": task["description"],
        "cronExpression": cron,
        "agentPrompt": scope + "\n\n" + prompt,
        "agent": agent,
        "agentMode": "autonomous",
        "modelTier": model,
        "owner": "__ALERT_EMAIL__" if reference else os.environ.get("ALERT_EMAIL", ""),
    }


def render_api_payloads():
    return [
        {
            key: value
            for key, value in render_task(task).items()
            if key not in {"id", "yaml", "tags", "owner"}
        }
        for task in select_tasks(load_manifest())
    ]


def _quoted(value):
    return json.dumps(value, ensure_ascii=False)


def render_yaml(task):
    item = render_task(task, reference=True)
    description = textwrap.wrap(item["description"], width=88)
    prompt_lines = item["agentPrompt"].splitlines()
    lines = [
        "# Generated by render_tasks.py from task-manifest.json and prompts/.",
        "# Do not edit this file directly; run: python3 render_tasks.py write",
        "apiVersion: azuresre.ai/v1",
        "kind: ScheduledTask",
        "metadata:",
        f"  name: {_quoted(item['name'])}",
        f"  owner: {_quoted(item['owner'])}",
        "  tags:",
        *(f"    - {tag}" for tag in item["tags"]),
        "spec:",
        f"  name: {_quoted(item['name'])}",
        "  description: >-",
        *(f"    {line}" for line in description),
        f"  agent: {_quoted(item['agent'])}",
        f"  cron: {_quoted(item['cronExpression'])}",
        f"  modelTier: {_quoted(item['modelTier'])}",
        "  agentPrompt: |",
        *(f"    {line}" if line else "" for line in prompt_lines),
    ]
    return "\n".join(lines) + "\n"


def write_or_check(check):
    drift = []
    tasks, retired = _load_manifest_data()
    for task in tasks:
        path = ROOT / task["yaml"]
        expected = render_yaml(task)
        if check:
            if not path.is_file() or path.read_text(encoding="utf-8") != expected:
                drift.append(str(path.relative_to(ROOT)))
        else:
            path.write_text(expected, encoding="utf-8")
    for task in retired:
        path = ROOT / task["yaml"]
        if path.exists():
            if check:
                drift.append(str(path.relative_to(ROOT)))
            else:
                path.unlink()
    if drift:
        print("Generated scheduled-task YAML drift: " + ", ".join(drift), file=sys.stderr)
        return 1
    return 0


def select_tasks(tasks, selection=None):
    """Filter manifest tasks by TASK_IDS (comma-separated ids; empty or "all" = every task)."""
    raw = os.environ.get("TASK_IDS", "") if selection is None else selection
    wanted = [item.strip() for item in raw.split(",") if item.strip()]
    if not wanted or [item.casefold() for item in wanted] == ["all"]:
        return list(tasks)
    known = [task["id"] for task in tasks]
    unknown = [item for item in wanted if item not in known]
    if unknown:
        raise ValueError(
            "Unknown TASK_IDS: " + ", ".join(unknown) + ". Valid ids: " + ", ".join(known)
        )
    return [task for task in tasks if task["id"] in wanted]


def write_install_plan(existing_path, output_dir):
    tasks, retired = _load_manifest_data()
    tasks = select_tasks(tasks)
    existing = _task_list(json.loads(existing_path.read_text(encoding="utf-8")))
    output_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    expected = {"tasks": [], "retiredNames": []}
    selected_ids = {task["id"] for task in tasks}
    if reset_task_settings() and existing:
        print(
            "  ! RESET_TASK_SETTINGS=1: installed tasks take the pack defaults and the "
            "variables set for this run"
        )

    for index, task in enumerate(tasks, start=1):
        task_name = _task_name(task)
        matches = [item for item in existing if item.get("name") == task_name]
        if len(matches) > 1:
            raise ValueError(f"Multiple scheduled tasks have canonical name: {task_name}")
        current = matches[0] if matches else {}
        overrides, kept, warnings = existing_overrides(task, current)
        for line in kept:
            print(f"  = {task_name}: {line}")
        for line in warnings:
            print(f"  ! {task_name}: {line}")
        payload = {
            key: value
            for key, value in render_task(task, overrides=overrides).items()
            if key not in {"id", "yaml", "tags", "owner"}
        }
        current_id = _api_id(current.get("id"))
        if matches and not current_id:
            raise ValueError(f"Existing scheduled task has no id: {payload['name']}")
        body_name = f"task-{index}.json"
        (output_dir / body_name).write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        row = (
            body_name,
            payload["name"],
            payload["agent"],
            payload["cronExpression"],
            current_id,
            _optional_plain_value("scheduled task agent", current.get("agent")),
            _optional_plain_value("scheduled task status", current.get("status")),
        )
        rows.append("\x1f".join(row))
        expected["tasks"].append(
            {"name": payload["name"], "agent": payload["agent"]}
        )

    retired_rows = []
    for task in retired:
        name = _plain_value(
            task["nameEnv"], _env(task["nameEnv"], task["defaultName"])
        )
        successor = RETIRED_SUCCESSORS.get(task["id"])
        if successor not in selected_ids:
            # Deleting it here would remove its report or email with nothing replacing it.
            if any(item.get("name") == name for item in existing):
                print(
                    f"  ! Leaving retired task '{name}' in place: its replacement "
                    f"'{successor}' is not in TASK_IDS for this run"
                )
            continue
        expected["retiredNames"].append(name)
        for item in existing:
            if item.get("name") == name:
                retired_id = _api_id(item.get("id"))
                if not retired_id:
                    raise ValueError(f"Retired scheduled task has no id: {name}")
                retired_rows.append(
                    "\x1f".join(
                        (
                            retired_id,
                            name,
                        )
                    )
                )

    report_names = [
        _plain_value(
            task["reportNameEnv"],
            _env(task["reportNameEnv"], task["defaultReportName"]),
        )
        for task in tasks
        if task.get("reportNameEnv")
    ]
    (output_dir / "task-plan.tsv").write_text(
        "\n".join(rows) + "\n", encoding="utf-8"
    )
    (output_dir / "task-count.txt").write_text(f"{len(rows)}\n", encoding="utf-8")
    (output_dir / "retired-plan.tsv").write_text(
        ("\n".join(retired_rows) + "\n") if retired_rows else "",
        encoding="utf-8",
    )
    (output_dir / "reports.txt").write_text(
        "\n".join(report_names) + "\n", encoding="utf-8"
    )
    (output_dir / "expected-tasks.json").write_text(
        json.dumps(expected, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def verify_install(existing_path, expected_path):
    existing = _task_list(json.loads(existing_path.read_text(encoding="utf-8")))
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    failures = []
    for item in expected["tasks"]:
        matches = [
            task
            for task in existing
            if task.get("name") == item["name"] and task.get("agent") == item["agent"]
        ]
        if len(matches) != 1:
            failures.append(
                f"expected exactly one task on {item['agent']}: {item['name']}"
            )
    for name in expected["retiredNames"]:
        if any(task.get("name") == name for task in existing):
            failures.append(f"retired task is still present: {name}")
    if failures:
        print("Scheduled-task verification failed:", file=sys.stderr)
        for failure in failures:
            print(f"- {failure}", file=sys.stderr)
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=("api", "reports", "write", "check", "install-plan", "verify-install"),
    )
    parser.add_argument(
        "--base64-lines",
        action="store_true",
        help="for api, emit one base64-encoded JSON payload per line",
    )
    parser.add_argument("--existing", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--expected", type=Path)
    args = parser.parse_args()
    if args.command == "write":
        return write_or_check(False)
    if args.command == "check":
        return write_or_check(True)
    if args.command == "reports":
        for task in load_manifest():
            if task.get("reportNameEnv"):
                print(_env(task["reportNameEnv"], task["defaultReportName"]))
        return 0
    if args.command == "install-plan":
        if args.existing is None or args.output_dir is None:
            parser.error("install-plan requires --existing and --output-dir")
        write_install_plan(args.existing, args.output_dir)
        return 0
    if args.command == "verify-install":
        if args.existing is None or args.expected is None:
            parser.error("verify-install requires --existing and --expected")
        return verify_install(args.existing, args.expected)

    payloads = render_api_payloads()
    if args.base64_lines:
        for payload in payloads:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
            print(base64.b64encode(raw).decode())
    else:
        json.dump(payloads, sys.stdout, ensure_ascii=False, indent=2)
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
