"""Deterministic static FinOps report renderer tests."""

import copy
import hashlib
import html
import importlib.util
import json
import re
from pathlib import Path

import pytest


PATH = (
    Path(__file__).resolve().parents[1]
    / "plugins"
    / "finops"
    / "skills"
    / "finops-report-renderer"
    / "render.py"
)
SPEC = importlib.util.spec_from_file_location("finops_report_renderer", PATH)
renderer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(renderer)

MODELS_PATH = PATH.with_name("models.py")
MODELS_SPEC = importlib.util.spec_from_file_location("finops_report_models", MODELS_PATH)
models = importlib.util.module_from_spec(MODELS_SPEC)
MODELS_SPEC.loader.exec_module(models)

REFRESHED_AT = "2026-08-07T01:30:00Z"
SCOPE = "/subscriptions/sub/resourceGroups/managed"
EVIL = '<script>alert("owned")</script>'


def _model():
    return {
        "title": "FinOps: Cost Overview",
        "description": "Daily snapshot <safe>",
        "refreshedAt": "2026-08-07T01:30:00Z",
        "scopeSummary": ["/subscriptions/sub/resourceGroups/managed"],
        "partial": True,
        "warnings": ["Billing is still settling."],
        "metrics": [
            {
                "label": "30-day spend",
                "value": "$123.45",
                "detail": "ActualCost",
                "tone": "warning",
            }
        ],
        "chart": {
            "type": "line",
            "label": "Daily cost",
            "labels": ["Aug 1", "Aug 2"],
            "values": [12.3, 14.8],
        },
        "sections": [
            {
                "title": "Top services",
                "description": "Ranked by cost.",
                "columns": ["Service", "Cost"],
                "rows": [["Storage<script>", "$80.00"]],
            }
        ],
    }


def test_render_is_deterministic_secure_and_static():
    first = renderer.render_report(_model())
    second = renderer.render_report(_model())

    assert first == second
    assert "Content-Security-Policy" in first
    assert "nonce=\"{REPORT_NONCE}\"" in first
    assert "sha384-vsrfeLOOY6KuIYKDlmVH5UiBmgIdB1oEf7p01YgWHuqmOHfZr374+odEv96n9tNC" in first
    assert "window.sreagent" not in first
    assert "innerHTML" not in first
    assert "Storage&lt;script&gt;" in first
    assert "Daily snapshot &lt;safe&gt;" in first
    assert "Billing is still settling." in first


def test_render_handles_empty_sections_and_no_chart():
    model = {
        "title": "Empty",
        "refreshedAt": "2026-08-07T01:30:00Z",
        "sections": [
            {
                "title": "Rows",
                "columns": ["Name"],
                "rows": [],
                "emptyMessage": "Nothing found.",
            }
        ],
    }
    output = renderer.render_report(model)

    assert "Nothing found." in output
    assert "chart.umd.min.js" not in output
    assert "No headline metrics were produced." in output


def test_render_rejects_invalid_shapes():
    with pytest.raises(ValueError, match="title is required"):
        renderer.render_report({"refreshedAt": "now"})
    with pytest.raises(ValueError, match="equal length"):
        renderer.render_report(
            {
                "title": "Bad",
                "refreshedAt": "now",
                "chart": {"label": "x", "labels": ["a"], "values": []},
            }
        )


def test_write_report_creates_file(tmp_path):
    path = tmp_path / "nested" / "report.html"
    assert renderer.write_report(_model(), path) == str(path)
    assert path.read_text(encoding="utf-8").startswith("<!doctype html>")


def _context():
    return {
        "refreshed_at": REFRESHED_AT,
        "scope_summary": [SCOPE],
        "partial": True,
        "warnings": ["Scope z failed.", "Billing is settling."],
        "scope_coverage": [
            {
                "scope": SCOPE,
                "status": "partial",
                "included": 4,
                "excluded": 2,
                "unattributed": 1,
                "cost_usd": 30.03,
                "partial": True,
                "detail": EVIL,
            }
        ],
    }


def _overview():
    return {
        "total_usd": 30.03,
        "daily": [
            {"date": "2026-08-02", "cost_usd": 20.02},
            {"date": "2026-08-01", "cost_usd": 10.01},
        ],
        "by_service": [
            {"service": EVIL, "cost_usd": 15.015},
            {"service": "Storage", "cost_usd": 15.015},
        ],
        "by_resource_group": [
            {"resource_group": "rg-b", "cost_usd": 10},
            {"resource_group": "rg-a", "cost_usd": 20.03},
        ],
    }


def _rightsizing():
    return [
        {
            "resourceId": f"{SCOPE}/providers/Microsoft.Compute/virtualMachines/{EVIL}",
            "resourceType": "microsoft.compute/virtualmachines",
            "kind": "oversized",
            "currentSku": "D4",
            "recommendedAction": "Resize",
            "currentMonthlyUsd": 1.0,
            "estMonthlySavingsUsd": 0.1,
            "validated": True,
            "evidence": ["p95 CPU 4%"],
            "sources": ["azure-monitor"],
        },
        {
            "resourceId": f"{SCOPE}/providers/Microsoft.Compute/virtualMachines/vm-b",
            "resourceType": "microsoft.compute/virtualmachines",
            "kind": "advisor",
            "currentSku": "D2",
            "recommendedAction": "Verify and resize",
            "currentMonthlyUsd": 2.0,
            "estMonthlySavingsUsd": 0.2,
            "validated": None,
            "evidence": ["Advisor only"],
            "sources": ["advisor"],
        },
        {
            "resourceId": f"{SCOPE}/providers/Microsoft.Storage/storageAccounts/review",
            "resourceType": "microsoft.storage/storageaccounts",
            "kind": "review",
            "currentSku": "",
            "recommendedAction": "Review cost",
            "currentMonthlyUsd": 100,
            "estMonthlySavingsUsd": None,
            "validated": None,
            "evidence": [],
            "sources": ["cost"],
        },
    ]


def _budgets():
    return {
        "as_of": "2026-08-06",
        "budget_count": 2,
        "budgets": [
            {
                "name": "safe",
                "scope": SCOPE,
                "amount": 1000,
                "currency": "USD",
                "current_spend": 0,
                "pct_used": 0,
                "forecast_spend": 0,
                "forecast_source": "run-rate",
                "pct_forecast": 0,
                "status": "on_track",
                "breached_notifications": [],
                "mtd_crosscheck": None,
            },
            {
                "name": EVIL,
                "scope": SCOPE,
                "amount": 100,
                "currency": "USD",
                "current_spend": 110,
                "pct_used": 110,
                "forecast_spend": 150,
                "forecast_source": "azure",
                "pct_forecast": 150,
                "status": "over_budget",
                "breached_notifications": [
                    {"name": "actual_100", "threshold": 100, "type": "actual"}
                ],
                "mtd_crosscheck": None,
            },
        ],
        "summary": {
            "total_amount": 1100,
            "total_current": 110,
            "total_forecast": 150,
            "over_budget": 1,
            "forecast_over": 0,
            "at_risk": 0,
            "on_track": 1,
        },
        "gates": [{"name": EVIL, "reason": "current spend is over", "status": "over_budget"}],
        "no_budgets": False,
    }


def _optimization():
    finding = _rightsizing()[1]
    return {
        "as_of": "2026-08-06",
        "headline": {
            "total_monthly_spend": 500,
            "potential_monthly_savings": 0.2,
            "anomaly_count": 1,
            "top_anomaly_impact_usd": 90,
            "budgets_over": 0,
            "budgets_forecast_over": 1,
            "budgets_at_risk": 0,
            "untagged_usd": 40,
            "unallocated_pct": 8,
        },
        "priorities": [
            {
                "rank": 2,
                "category": "rightsizing",
                "impact_type": "savings",
                "impact_usd": 0.2,
                "title": "Resize vm-b",
                "detail": "advisor",
                "action": "Verify and resize",
                "validated": None,
            },
            {
                "rank": 1,
                "category": "budget",
                "impact_type": "overrun",
                "impact_usd": 200,
                "title": EVIL,
                "detail": "forecast over",
                "action": "Review",
                "validated": None,
            },
        ],
        "rightsizing": {
            "potential_monthly_savings": 0.2,
            "count": 1,
            "top": [finding],
        },
        "anomalies": {
            "count": 1,
            "top_impact_usd": 90,
            "top": [
                {
                    "kind": "spike",
                    "dimension": "service",
                    "value": "Compute",
                    "current_usd": 100,
                    "baseline_mean_usd": 10,
                    "impact_usd": 90,
                }
            ],
        },
        "budgets": {
            "no_budgets": False,
            "summary": {},
            "over": [],
            "forecast_over": [
                {
                    "name": "prod",
                    "status": "forecast_over",
                    "currency": "USD",
                    "current_spend": 800,
                    "amount": 1000,
                    "forecast_spend": 1200,
                    "forecast_source": "run-rate",
                }
            ],
            "at_risk": [],
        },
        "governance": {
            "untagged_usd": 40,
            "unallocated_usd": 40,
            "unallocated_pct": 8,
            "untagged_top": [{"resourceId": EVIL, "monthly_usd": 40}],
            "tag_hygiene": [
                {
                    "canonical": "prod",
                    "variants": {"Prod": 20, "prod": 10},
                    "cost_affected": 30,
                }
            ],
            "budget_gates": [
                {
                    "name": "prod",
                    "status": "forecast_over",
                    "overrun_usd": 200,
                    "currency": "USD",
                }
            ],
        },
    }


def _ai_spend():
    return {
        "as_of": "2026-08-06",
        "total_ai_usd": 30.03,
        "resource_count": 2,
        "model_count": 2,
        "by_service_family": [
            {"service_family": "Machine Learning", "monthly_usd": 10, "pct": 33.3},
            {
                "service_family": "Cognitive Services / OpenAI",
                "monthly_usd": 20.03,
                "pct": 66.7,
            },
        ],
        "by_meter_type": [
            {"meter_type": "compute", "monthly_usd": 0.2, "pct": 0.7},
            {"meter_type": "model_token", "monthly_usd": 0.1, "pct": 0.3},
            {"meter_type": "model_token", "monthly_usd": 19.73, "pct": 65.7},
            {"meter_type": "other_cognitive", "monthly_usd": 10, "pct": 33.3},
        ],
        "by_resource": [
            {
                "resourceId": f"{SCOPE}/providers/Microsoft.CognitiveServices/accounts/a",
                "resourceName": EVIL,
                "kind": "AIServices",
                "service_family": "Cognitive Services / OpenAI",
                "monthly_usd": 20.03,
                "pct": 66.7,
                "top_model": "gpt-4o",
            }
        ],
        "by_model": [
            {"model": "gpt-4o-mini", "monthly_usd": 5, "pct": 25.2, "resource_count": 1},
            {"model": "gpt-4o", "monthly_usd": 14.83, "pct": 74.8, "resource_count": 1},
        ],
        "top_drivers": [
            {
                "resourceName": EVIL,
                "service_family": "Cognitive Services / OpenAI",
                "model": "gpt-4o",
                "meter_type": "model_token",
                "monthly_usd": 14.83,
            }
        ],
        "hints": [
            {
                "type": "commitment_opportunity",
                "target": EVIL,
                "detail": "Evaluate PTU.",
                "monthly_usd": 14.83,
            }
        ],
    }


def _reliability():
    return {
        "as_of": "2026-08-06",
        "total_usd": 1200,
        "resource_count": 2,
        "reliability_signal_count": 4,
        "coverage": {
            "cost_resource_count": 2,
            "reliability_resource_count": 2,
            "joined_resource_count": 1,
            "unmatched_reliability_count": 1,
            "subscription_level_event_count": 1,
        },
        "by_resource": [
            {
                "resourceId": f"{SCOPE}/providers/Microsoft.Compute/virtualMachines/a",
                "resourceName": EVIL,
                "resourceGroup": "managed",
                "service": "Compute",
                "monthly_usd": 1200,
                "pct": 100,
                "alert_count": 2,
                "sev_counts": {"Sev0": 0, "Sev1": 1, "Sev2": 1, "Sev3": 0, "Sev4": 0},
                "sev0": 0,
                "sev1": 1,
                "sev2": 1,
                "sev3": 0,
                "sev4": 0,
                "health_event_count": 1,
                "advisor_reliability_count": 1,
                "reliability_score": 14,
                "pain_per_1000_usd": 11.67,
                "risk_band": "high",
                "primary_signal": "alert",
            }
        ],
        "by_service": [
            {
                "service": "Compute",
                "monthly_usd": 1200,
                "resource_count": 1,
                "alert_count": 2,
                "health_event_count": 1,
                "advisor_reliability_count": 1,
                "reliability_score": 14,
                "pct": 100,
                "risk_band": "high",
            }
        ],
        "top_drivers": [],
        "hints": [
            {
                "type": "high_incident_low_spend",
                "target": "api",
                "detail": "Invest in resilience.",
                "monthly_usd": 50,
                "reliability_score": 12,
            },
            {
                "type": "high_spend_no_pain",
                "target": "batch",
                "detail": "Verify before rightsizing.",
                "monthly_usd": 2000,
                "reliability_score": 0,
            },
        ],
        "unmatched_reliability": [
            {
                "resourceId": f"{SCOPE}/providers/Microsoft.Web/sites/missing",
                "resourceName": "missing",
                "signal_type": "alert",
                "severity": "Sev2",
                "score": 3,
                "date": "2026-08-05",
                "detail": EVIL,
            }
        ],
        "data_quality": {
            "cost_partial": True,
            "sources_used": {
                "usage_details": True,
                "alerts": True,
                "resource_health": False,
                "advisor_highavailability": True,
            },
            "limitations": ["Alerts are weighted counts.", EVIL],
        },
    }


def _monthly():
    return {
        "month": "2026-09",
        "scorecard": {
            "score_pct": 40.0,
            "maturity": "crawl",
            "kpis": [
                {"id": "allocated_pct", "name": "Spend allocated", "capability": "Allocation",
                 "value": 80.0, "unit": "%", "target": 90, "higher_is_better": True,
                 "status": "warn", "action": EVIL, "detail": None},
                {"id": "budget_coverage_pct", "name": "Managed scopes with a budget",
                 "capability": "Budgeting (governance)", "value": 50.0, "unit": "%",
                 "target": 100, "higher_is_better": True, "status": "fail",
                 "action": "Create budgets.",
                 "detail": {"uncovered_scopes": ["/subscriptions/b", "/subscriptions/a"]}},
                {"id": "untagged_pct", "name": "Untagged spend",
                 "capability": "Allocation (tag governance)", "value": 2.0, "unit": "%",
                 "target": 5, "higher_is_better": False, "status": "pass", "action": None,
                 "detail": None},
                {"id": "budgets_over", "name": "Budgets over", "capability": "Budgeting",
                 "value": 0, "unit": "count", "target": 0, "higher_is_better": False,
                 "status": "pass", "action": None, "detail": None},
                {"id": "unit_cost_change_pct", "name": "Unit cost change",
                 "capability": "Unit economics", "value": None, "unit": "%", "target": 0,
                 "higher_is_better": False, "status": "unknown", "action": None,
                 "detail": None},
            ],
            "actions": [
                {"kpi": "allocated_pct", "status": "warn", "action": EVIL},
                {"kpi": "budget_coverage_pct", "status": "fail", "action": "Create budgets."},
            ],
        },
        "forecast": {
            "available": True, "month": "2026-09", "next_month": "2026-10",
            "month_to_date": 2900.0, "days_remaining": 1,
            "month_end_forecast": 3000.0, "month_end_low": 2950.0, "month_end_high": 3050.0,
            "next_month_forecast": 3100.0, "next_month_low": 2800.0, "next_month_high": 3400.0,
            "run_rate_30d": 3000.0, "method": "linear_trend", "confidence": "high",
            "budget_amount": 2800.0, "forecast_vs_budget_pct": 107.1,
            "budget_status": "forecast_over", "warnings": [],
        },
        "month_over_month": {
            "current_usd": 3000.0, "previous_usd": 2500.0, "delta_usd": 500.0, "delta_pct": 20.0,
            "by_owner": [
                {"owner": "web", "previous_usd": 1000, "current_usd": 1300, "delta_usd": 300,
                 "delta_pct": 30.0},
                {"owner": EVIL, "previous_usd": 1500, "current_usd": 1700, "delta_usd": 200,
                 "delta_pct": 13.3},
            ],
            "movers": {
                "new": [{"resourceId": "/s/r/new", "owner": "web", "previous_usd": 0,
                         "current_usd": 200, "delta_usd": 200, "delta_pct": None}],
                "increased": [{"resourceId": "/s/r/up", "owner": EVIL, "previous_usd": 100,
                               "current_usd": 300, "delta_usd": 200, "delta_pct": 200.0}],
                "decreased": [],
                "removed": [{"resourceId": "/s/r/gone", "owner": "web", "previous_usd": 50,
                             "current_usd": 0, "delta_usd": -50, "delta_pct": -100.0}],
            },
        },
        "routing": {
            "owners": [
                {"owner": "web", "total_usd": 60.0, "items": [
                    {"resourceId": "/s/r/a", "source": "waste", "amount_usd": 40.0,
                     "action": "Delete disk"},
                    {"resourceId": "/s/r/b", "source": "rightsizing", "amount_usd": 20.0,
                     "action": EVIL},
                ]},
            ],
            "unrouted": [{"resourceId": "/s/r/z", "source": "waste", "amount_usd": None,
                          "action": None}],
            "unrouted_usd": 0.0,
            "routed_pct": 100.0,
        },
        "unit_economics": {"unit": "request", "per": 1000, "cost_per_unit": 3.0,
                           "previous_cost_per_unit": 3.1, "change_pct": -3.2,
                           "trend": "improving", "interpretation": None, "warnings": []},
    }


def _digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _contains_exact(value, wanted):
    if isinstance(value, dict):
        return any(_contains_exact(item, wanted) for item in value.values())
    if isinstance(value, list):
        return any(_contains_exact(item, wanted) for item in value)
    return value == wanted


def _reverse_lists(value):
    copied = copy.deepcopy(value)
    if isinstance(copied, list):
        return list(reversed(copied))
    for key, item in copied.items():
        if isinstance(item, list):
            copied[key] = list(reversed(item))
        elif isinstance(item, dict):
            for child_key, child in item.items():
                if isinstance(child, list):
                    item[child_key] = list(reversed(child))
    return copied


def test_cost_overview_adapter_preserves_partial_scope_and_sorts():
    model = models.build_cost_overview_model(_overview(), **_context())

    assert model["partial"] is True
    assert model["refreshedAt"] == REFRESHED_AT
    assert model["scopeSummary"] == [SCOPE]
    assert model["chart"]["labels"] == ["2026-08-01", "2026-08-02"]
    assert model["sections"][0]["rows"] == [
        [EVIL, "$15.02"],
        ["Storage", "$15.02"],
    ]
    assert model["sections"][-1]["title"] == "Scope coverage"


def test_cost_overview_merges_resource_group_casing_and_labels_short_period():
    overview = _overview()
    overview["by_resource_group"] = [
        {"resource_group": "LAB-VWAN", "cost_usd": 1},
        {"resource_group": "lab-vwan", "cost_usd": 5},
        {"resource_group": "Lab-Vwan", "cost_usd": 1},
        {"resource_group": "rg-a", "cost_usd": 6.5},
        {"resource_group": "", "cost_usd": 0.5},
    ]
    model = models.build_cost_overview_model(overview, **_context())
    assert model["sections"][1]["rows"] == [
        ["lab-vwan", "$7.00"],
        ["rg-a", "$6.50"],
        ["(unattributed)", "$0.50"],
    ]
    assert model["metrics"][0]["label"] == "Period spend"
    assert "2026-08-01 to 2026-08-02 (2 days)" in model["metrics"][0]["detail"]

    overview["daily"] = [
        {"date": f"2026-08-{day:02d}", "cost_usd": 1} for day in range(1, 31)
    ]
    assert models.build_cost_overview_model(overview, **_context())["metrics"][0]["label"] == "30-day spend"


def test_rightsizing_adapter_uses_decimal_boundaries_and_verify_labels():
    model = models.build_rightsizing_savings_model(_rightsizing(), **_context())

    assert model["metrics"][0]["value"] == "$0.30"
    assert model["metrics"][1]["value"] == "2"
    assert model["metrics"][3]["value"] == "1"
    assert model["chart"]["values"] == [0.2, 0.1]
    review = model["sections"][1]
    assert review["title"] == "High spend, no idle rule yet — review"
    assert review["rows"][0][2] == "$100.00"
    assert all(row[2] != "review" for row in model["sections"][0]["rows"])
    assert model["sections"][0]["rows"][0][7] == "verify first"


def test_budget_adapter_gates_first_and_labels_estimates():
    model = models.build_budget_status_model(_budgets(), **_context())

    assert model["sections"][0]["rows"][0][0] == "over_budget"
    assert model["sections"][1]["rows"][0][0] == EVIL
    assert "Run-rate forecasts are estimates" in " ".join(model["warnings"])
    assert "asynchronously" in " ".join(model["warnings"])
    assert model["chart"]["label"].endswith("(100% = budget limit)")
    assert model["metrics"][0]["detail"] == "Configured amount"

    nested = _budgets()
    nested["summary"]["nested_excluded"] = 3
    detail = models.build_budget_status_model(nested, **_context())["metrics"][0]["detail"]
    assert detail == "Top-level budgets only; 3 nested budgets not double-counted"


def test_cost_optimization_adapter_keeps_impact_types_separate():
    model = models.build_cost_optimization_model(_optimization(), **_context())

    priorities = model["sections"][0]["rows"]
    assert priorities[0][2] == "overrun"
    assert priorities[1][2] == "savings"
    assert model["metrics"][1]["value"] == "$0.20"
    assert model["metrics"][4]["value"] == "$40.00"
    assert priorities[1][-1] == "verify first"
    assert "Run-rate budget forecasts are estimates." in model["warnings"]


def test_ai_spend_adapter_keeps_token_and_compute_separate():
    model = models.build_ai_spend_model(_ai_spend(), **_context())

    assert model["metrics"][3]["value"] == "$19.83"
    assert model["metrics"][4]["value"] == "$0.20"
    assert model["chart"]["labels"] == ["gpt-4o", "gpt-4o-mini"]
    assert model["sections"][-3]["rows"][0][-1] == "$14.83"
    assert model["sections"][-2]["rows"][0][-1] == "verify first"


def test_cost_vs_reliability_adapter_preserves_quality_and_signal_fields():
    model = models.build_cost_vs_reliability_model(_reliability(), **_context())

    assert model["partial"] is True
    assert model["metrics"][3]["value"] == "50.0%"
    spend_row = model["sections"][0]["rows"][0]
    assert spend_row[4:8] == ["2", "0/1/1/0/0", "1", "1"]
    assert spend_row[8:] == ["14", "11.67", "high", "alert"]
    assert model["sections"][2]["rows"][0][0] == "high_incident_low_spend"
    assert model["sections"][3]["rows"][0][0] == "high_spend_no_pain"
    assert any(row[0] == "limitation" for row in model["sections"][5]["rows"])
    assert "complete incident system" in " ".join(model["warnings"])


@pytest.mark.parametrize(
    ("builder", "empty"),
    [
        (
            models.build_cost_overview_model,
            {"total_usd": 0, "daily": [], "by_service": [], "by_resource_group": []},
        ),
        (models.build_rightsizing_savings_model, []),
        (
            models.build_budget_status_model,
            {
                "budgets": [],
                "summary": {
                    "total_amount": 0,
                    "total_current": 0,
                    "total_forecast": 0,
                    "over_budget": 0,
                    "forecast_over": 0,
                    "at_risk": 0,
                    "on_track": 0,
                },
                "gates": [],
                "no_budgets": True,
            },
        ),
        (
            models.build_cost_optimization_model,
            {
                "headline": {},
                "priorities": [],
                "rightsizing": {},
                "anomalies": {},
                "budgets": {},
                "governance": {},
            },
        ),
        (
            models.build_ai_spend_model,
            {
                "total_ai_usd": 0,
                "resource_count": 0,
                "model_count": 0,
                "by_service_family": [],
                "by_meter_type": [],
                "by_resource": [],
                "by_model": [],
                "top_drivers": [],
                "hints": [],
            },
        ),
        (
            models.build_cost_vs_reliability_model,
            {
                "total_usd": 0,
                "resource_count": 0,
                "reliability_signal_count": 0,
                "coverage": {},
                "by_resource": [],
                "by_service": [],
                "hints": [],
                "unmatched_reliability": [],
                "data_quality": {},
            },
        ),
        (models.build_monthly_review_model, {"scorecard": {}}),
    ],
)
def test_all_adapters_render_empty_states(builder, empty):
    model = builder(empty, refreshed_at=REFRESHED_AT)
    output = renderer.render_report(model)

    assert output.startswith("<!doctype html>")
    assert "No data points for this period." in output
    assert "class=\"empty\"" in output


@pytest.mark.parametrize(
    ("builder", "fixture", "model_hash", "html_hash"),
    [
        (
            models.build_cost_overview_model,
            _overview,
            "0bc01ba86ac27849b78578c565b7d171389c2f3693299afe9e637876d75295e4",
            "2e2c1d33b905a28a5c4fe08b2288bfb82efaba87a9eaf549277494d2788bb382",
        ),
        (
            models.build_rightsizing_savings_model,
            _rightsizing,
            "922f21966a65396a808dc565f07d13e0c189bb69e3a753380b0b77f2bb5a51c8",
            "59c7f0fa33db2fc07bf3f0c491d1f44eb01718466409991c294bc945b5ee5e8a",
        ),
        (
            models.build_budget_status_model,
            _budgets,
            "5d721912353be19a630f133f843c0c871d9c52591d65452f1b4ac304819e1d17",
            "c63a96f8995cdef1ff6d69d8d7763e2c4fd5dc757a40437e92203458cdf37e2e",
        ),
        (
            models.build_cost_optimization_model,
            _optimization,
            "324e3991cf33d55934d7b6d14c8cc1bc8fa6c5baad94ef9c523fb741b03a12ba",
            "ab35fc4f2c6b25c8b4f5ae69269fd232b25cbcfdd772d3289f5420b1d60b6858",
        ),
        (
            models.build_ai_spend_model,
            _ai_spend,
            "8201c41553e3eb788402877f6eac74b559cbd31a5c8581cbe80e0512acc06c03",
            "b01e7844a80e4838300d55466396709d745e68fa9ddfd93a289be395895482dc",
        ),
        (
            models.build_cost_vs_reliability_model,
            _reliability,
            "bb35cd6111a0fc4265b175f1f3e601af425597ef25ae3ac534668ced6460c5ce",
            "d3173ded6116a08ed74792778d9fbeee3ea1c010ccf31d4e48e5ce93a7f625d6",
        ),
        (
            models.build_monthly_review_model,
            _monthly,
            "66e02f9236937e28c24965f1bb834ca9734571a748088aed8875803fde167bbf",
            "1080929ff34dfbe1593d7421a6be8a4101149874d124c22be850aa63fb0ddf53",
        ),
    ],
)
def test_adapter_models_and_html_have_stable_hashes(
    builder, fixture, model_hash, html_hash
):
    original = builder(fixture(), **_context())
    reordered = builder(_reverse_lists(fixture()), **_context())
    rendered = renderer.render_report(original)

    assert _digest(original) == _digest(reordered) == model_hash
    assert hashlib.sha256(rendered.encode()).hexdigest() == html_hash
    assert hashlib.sha256(renderer.render_report(reordered).encode()).hexdigest() == html_hash


@pytest.mark.parametrize(
    ("builder", "fixture"),
    [
        (models.build_cost_overview_model, _overview),
        (models.build_rightsizing_savings_model, _rightsizing),
        (models.build_budget_status_model, _budgets),
        (models.build_cost_optimization_model, _optimization),
        (models.build_ai_spend_model, _ai_spend),
        (models.build_cost_vs_reliability_model, _reliability),
        (models.build_monthly_review_model, _monthly),
    ],
)
def test_malicious_strings_are_unescaped_in_models_and_escaped_at_render(builder, fixture):
    model = builder(fixture(), **_context())
    output = renderer.render_report(model)

    assert _contains_exact(model, EVIL)
    assert EVIL not in output
    assert "&lt;script&gt;alert(&quot;owned&quot;)&lt;/script&gt;" in output


def test_adapters_require_supplied_refresh_and_reject_unsafe_numbers():
    with pytest.raises(ValueError, match="refreshed_at is required"):
        models.build_cost_overview_model({"total_usd": 0}, refreshed_at="")
    with pytest.raises(ValueError, match="finite number"):
        models.build_cost_overview_model(
            {"total_usd": "1.00"}, refreshed_at=REFRESHED_AT
        )
    with pytest.raises(ValueError, match="finite number"):
        models.build_ai_spend_model(
            {
                "total_ai_usd": float("nan"),
                "resource_count": 0,
                "model_count": 0,
            },
            refreshed_at=REFRESHED_AT,
        )


def test_model_adapters_have_no_clock_or_network_access():
    source = MODELS_PATH.read_text(encoding="utf-8")

    assert "datetime" not in source
    assert "date.today" not in source
    assert "socket" not in source
    assert "requests" not in source
    assert "urllib" not in source


def test_skill_documents_all_adapter_apis():
    skill = MODELS_PATH.with_name("SKILL.md").read_text(encoding="utf-8")

    for name in models.__all__:
        assert name in skill
    assert "refreshed_at" in skill
    assert "scope_coverage" in skill
    assert "write_report(model, output_path)" in skill

def test_budget_status_does_not_sum_mixed_currencies():
    result = {
        "budgets": [
            {"name": "usd", "scope": "/subscriptions/a", "currency": "USD", "amount": 100,
             "current_spend": 10, "pct_used": 10, "forecast_spend": 20, "pct_forecast": 20,
             "forecast_source": "azure", "status": "on_track", "breached_notifications": []},
            {"name": "eur", "scope": "/subscriptions/b", "currency": "EUR", "amount": 500,
             "current_spend": 50, "pct_used": 10, "forecast_spend": 100, "pct_forecast": 20,
             "forecast_source": "azure", "status": "on_track", "breached_notifications": []},
        ],
        "summary": {"currency": None, "total_amount": None, "total_current": None,
                    "total_forecast": None, "on_track": 2},
        "gates": [],
    }
    model = models.build_budget_status_model(result, refreshed_at="2026-08-07T01:30:00Z")
    metrics = {m["label"]: m for m in model["metrics"]}
    assert metrics["Portfolio budget"]["value"] == "—"
    assert metrics["Portfolio budget"]["detail"] == "Mixed currencies"
    assert any("more than one currency" in w for w in model["warnings"])


def test_cost_optimization_adapter_adds_waste_and_commitment_sections_only_when_present():
    base = models.build_cost_optimization_model(_optimization(), **_context())
    result = copy.deepcopy(_optimization())
    result["waste"] = {
        "currency": "EUR",
        "potential_monthly_savings": 32.85,
        "top": [{"resourceId": EVIL, "kind": "orphan", "reason": "NAT gateway attached to no subnet",
                 "monthlyCost": 32.85, "estMonthlySavings": 32.85,
                 "recommendedAction": "Delete"}],
    }
    result["commitments"] = {
        "currency": "USD",
        "potential_monthly_savings": 400.0,
        "best_family": "reservation",
        "coverage_pct": 35.0,
        "unused_commitment_cost": 120.0,
        "purchases": [
            {"family": "reservation", "term": "P3Y", "sku": "D4s_v5",
             "est_monthly_savings": 400.0},
            {"family": "savings_plan", "term": "P3Y", "sku": "Compute_Savings_Plan",
             "est_monthly_savings": 350.0},
        ],
        "underutilized": [{"kind": "reservation", "name": "ri1", "utilization": 40.0,
                           "action": "Exchange"}],
        "expiring": [{"kind": "savings_plan", "name": "sp1", "days_to_expiry": 12}],
        "hybrid_benefit": [{"resourceId": "/vm/win", "license": "Windows Server",
                            "monthly_cost": None}],
    }
    model = models.build_cost_optimization_model(result, **_context())

    assert model["metrics"][: len(base["metrics"])] == base["metrics"]
    labels = [m["label"] for m in model["metrics"][len(base["metrics"]):]]
    assert labels == ["Waste cleanup savings", "Rate optimization savings", "Commitment coverage"]
    assert model["metrics"][len(base["metrics"])]["value"] == "32.85 EUR"
    titles = [s["title"] for s in model["sections"]]
    assert titles.index("Waste cleanup") < titles.index("Rate optimization (commitments)")
    assert titles[-1] == base["sections"][-1]["title"]
    rate = next(s for s in model["sections"] if s["title"].startswith("Rate optimization"))
    assert [r[0] for r in rate["rows"]] == [
        "buy (headline)", "buy (alternative)", "underutilized", "expiring", "hybrid benefit"]
    assert rate["rows"][2][3] == "40.0%"
    html = renderer.render_report(model)
    assert EVIL not in html
    assert "Rate optimization (commitments)" in html

def test_ai_spend_adapter_renders_optional_splits_and_new_verify_hints():
    result = _ai_spend()
    result["by_token_direction"] = [
        {"token_direction": "input", "monthly_usd": 15, "pct": 75.6},
    ]
    result["by_deployment_type"] = [
        {"deployment_type": "global", "monthly_usd": 19.83, "pct": 100},
    ]
    result["by_project"] = [{"project": "support-bot", "monthly_usd": 20.03, "pct": 100}]
    result["hints"].append(
        {"type": "prompt_caching_verify", "target": "input", "detail": "Check cache.", "monthly_usd": 15}
    )
    model = models.build_ai_spend_model(result, **_context())

    split = model["sections"][0]["rows"]
    assert ["token direction", "input", "$15.00", "75.6%"] in split
    assert ["deployment type", "global", "$19.83", "100.0%"] in split
    assert ["Foundry project", "support-bot", "$20.03", "100.0%"] in split
    hint_rows = [row for section in model["sections"] for row in section["rows"]
                 if row and row[0] == "prompt_caching_verify"]
    assert hint_rows[0][-1] == "verify first"


def test_monthly_review_adapter_orders_kpis_owners_and_flags_missing_inputs():
    model = models.build_monthly_review_model(_monthly(), **_context())

    assert model["title"] == "FinOps: Monthly Review"
    assert [m["label"] for m in model["metrics"]] == [
        "FinOps score", "KPIs passing", "Month-end forecast",
        "Month-over-month change", "Owner-routed findings",
    ]
    assert model["metrics"][1]["value"] == "2 of 4"
    assert model["metrics"][2]["tone"] == "critical"
    sections = {s["title"]: s for s in model["sections"]}
    kpi_rows = sections["KPI scorecard"]["rows"]
    assert [r[4] for r in kpi_rows] == ["fail", "warn", "unknown", "pass", "pass"]
    assert kpi_rows[0][3] == "≥ 100.0%"
    governance = sections["Governance checks"]["rows"]
    assert governance[0][4] == "uncovered_scopes: /subscriptions/a, /subscriptions/b"
    assert sections["Owner actions"]["rows"][-1][0] == "needs an owner tag"
    assert sections["Top resource movers"]["rows"][-1][0] == "removed"
    assert model["chart"]["labels"] == ["web", EVIL]

    bare = models.build_monthly_review_model({"scorecard": {}}, refreshed_at=REFRESHED_AT)
    assert "Forecast was not supplied." in bare["warnings"]
    assert "Month-over-month variance was not supplied." in bare["warnings"]
    assert "Next FinOps iteration" not in [s["title"] for s in bare["sections"]]

    practice = models.build_monthly_review_model(
        {"scorecard": {"next_iteration_focus": ["Allocation", "Forecasting"],
                       "benchmarks": [{"id": "anomaly_impact_usd", "name": "Impact",
                                       "value": 40, "unit": "USD"},
                                      {"id": "anomaly_count", "name": "Count",
                                       "value": 1, "unit": "count"}]}},
        refreshed_at=REFRESHED_AT)
    sections = {s["title"]: s for s in practice["sections"]}
    assert sections["Next FinOps iteration"]["rows"] == [["1", "Allocation"], ["2", "Forecasting"]]
    assert sections["Benchmarks"]["rows"][0] == ["Impact", "$40.00"]
    assert "Forecast record" not in sections


def test_monthly_review_owner_actions_label_daily_impact_and_scope_level_rows():
    review = _monthly()
    vm = "/subscriptions/0/resourceGroups/rg-app/providers/Microsoft.Compute/virtualMachines/vm1"
    review["routing"] = {
        "owners": [{"owner": "web", "total_usd": 30.0, "items": [
            {"resourceId": vm, "source": "spike", "amount_usd": 12.5, "amount_basis": "daily",
             "action": "Investigate"},
            {"resourceId": vm, "source": "idle + rightsizing", "amount_usd": 30.0,
             "amount_basis": "monthly", "action": "Resize"},
        ]}],
        "unrouted": [{"resourceId": "", "source": "orphan", "amount_usd": 5.0, "action": None}],
        "scope_level": [{"resourceId": "rg-app", "dimension": "resourceGroup", "source": "spike",
                         "amount_usd": 40.0, "amount_basis": "daily", "action": "Investigate"}],
        "unrouted_usd": 5.0,
        "routed_pct": 85.7,
    }
    model = models.build_monthly_review_model(review, **_context())
    section = {s["title"]: s for s in model["sections"]}["Owner actions"]
    assert section["columns"][-1] == "Est. impact"
    assert section["rows"] == [
        ["web", "idle + rightsizing", "vm1 (rg-app)", "Resize", "$30.00"],
        ["web", "spike", "vm1 (rg-app)", "Investigate", "$12.50/day"],
        ["needs an owner tag", "orphan", "(unknown)", "", "$5.00"],
        ["resourceGroup-level (no single owner)", "spike", "rg-app", "Investigate", "$40.00/day"],
    ]
    metric = next(m for m in model["metrics"] if m["label"] == "Owner-routed findings")
    assert metric["detail"] == "$5.00/month needs an owner tag"

    review["routing"]["owners"][0]["items"][0]["amount_basis"] = "weekly"
    with pytest.raises(ValueError, match="amount_basis"):
        models.build_monthly_review_model(review, **_context())


def test_monthly_review_actions_show_kpi_names_not_ids():
    review = _monthly()
    legacy = models.build_monthly_review_model(review, **_context())
    rows = {s["title"]: s for s in legacy["sections"]}["Ordered actions"]["rows"]
    # Older scorecards have no action name: fall back to the KPI row's name.
    assert rows[0][:2] == ["fail", "Managed scopes with a budget"]
    assert rows[1][:2] == ["warn", "Spend allocated"]

    review["scorecard"]["actions"][0]["name"] = "Spend allocated to an owner"
    named = models.build_monthly_review_model(review, **_context())
    rows = {s["title"]: s for s in named["sections"]}["Ordered actions"]["rows"]
    assert rows[1][1] == "Spend allocated to an owner"
    assert all(r[1] not in {"allocated_pct", "budget_coverage_pct"} for r in rows)


def test_monthly_review_forecast_record_round_trips_through_scorecard_parser():
    review = _monthly()
    review["forecast"]["as_of"] = "2026-09-30"
    model = models.build_monthly_review_model(review, **_context())
    record = {s["title"]: s for s in model["sections"]}["Forecast record"]["rows"]
    assert record == [["finops-forecast-record:v1 month=2026-10 forecast=3100.00 as_of=2026-09-30"]]

    spec = importlib.util.spec_from_file_location(
        "scorecard_rt", PATH.parents[1] / "finops-kpi-scorecard" / "scorecard.py")
    scorecard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scorecard)
    assert scorecard.FORECAST_RECORD_PREFIX == models.FORECAST_RECORD_PREFIX
    parsed = scorecard.parse_forecast_record(renderer.render_report(model), "2026-10")
    assert parsed == {"month": "2026-10", "forecast": 3100.0, "as_of": "2026-09-30"}

    review["forecast"]["as_of"] = "not-a-date"
    bad = models.build_monthly_review_model(review, **_context())
    assert "Forecast record" not in [s["title"] for s in bad["sections"]]


def test_refreshed_time_is_human_readable_and_chart_titled():
    model = _model()
    model["refreshedAt"] = "2026-10-23T03:47:30.919138+00:00"
    model["chart"] = {"type": "line", "label": "Daily cost (USD)", "labels": [], "values": []}
    output = renderer.render_report(model)
    assert "Last refreshed: 2026-10-23 03:47 UTC" in output
    assert "<h2>Daily cost (USD)</h2>" in output
    assert "No data points for this period." in output
    assert "@media (max-width:640px)" in output
    model["refreshedAt"] = "today"
    assert "Last refreshed: today" in renderer.render_report(model)


def test_table_cells_keep_numbers_whole_and_wrap_long_ids():
    assert renderer._cell("$508.05") == '<td class="num">$508.05</td>'
    assert renderer._cell("98.1%") == '<td class="num">98.1%</td>'
    rid = "/subscriptions/s/resourceGroups/rg/providers/Microsoft.App/agents/a"
    cell = renderer._cell(rid)
    assert cell.startswith('<td class="rid" title="' + rid + '">')
    assert '<span class="rid-name">a</span>' in cell
    assert "rg · Microsoft.App/agents" in cell
    assert f"<code>{rid}</code>" in cell
    assert renderer._cell("x" * 40).startswith('<td class="long">')
    assert renderer._cell("governance") == "<td>governance</td>"


def test_status_cells_render_as_badges_without_changing_text():
    assert renderer._cell("forecast_over") == (
        '<td><span class="badge critical">forecast over</span></td>'
    )
    assert renderer._cell("Pass") == '<td><span class="badge good">Pass</span></td>'
    assert renderer._cell("at_risk") == '<td><span class="badge warning">at risk</span></td>'
    assert renderer._cell("Sev4") == '<td><span class="badge neutral">Sev4</span></td>'
    # Badges only apply to whole-cell status words, never to sentences.
    assert renderer._cell("fail to tag") == "<td>fail to tag</td>"
    assert renderer._cell("linear_trend") == '<td title="linear_trend">linear trend</td>'


def test_resource_id_cells_escape_every_attribute_and_text_part():
    hostile = '/subscriptions/s/resourceGroups/rg/providers/Microsoft.X/y/a"onmouseover=alert(1)'
    cell = renderer._cell(hostile)
    assert 'title="' in cell
    assert '"onmouseover' not in cell
    assert "&quot;onmouseover=alert(1)" in cell
    assert "<script" not in renderer._cell("<script>alert(1)</script>")


def _presentation_model(**overrides):
    model = {
        "title": "FinOps: Presentation",
        "description": "Presentation guard test.",
        "refreshedAt": REFRESHED_AT,
        "scopeSummary": ["/subscriptions/00000000-0000-0000-0000-000000000000"],
        "metrics": [
            {"label": "Spend", "value": "$1.00", "tone": "critical"},
            {"label": "Coverage", "value": "50%", "tone": "warning"},
            {"label": "Savings", "value": "$2.00", "tone": "good"},
        ],
        "sections": [],
    }
    model.update(overrides)
    return model


def test_every_warning_is_rendered_and_counted():
    warnings = [f"Data note {i} <b>{i}</b>" for i in range(7)]
    output = renderer.render_report(_presentation_model(warnings=warnings))
    for warning in warnings:
        assert html.escape(warning) in output
    assert "Data quality and methodology notes (7)" in output
    assert "7 data notes" in output
    assert "1 needs action" in output and "1 to watch" in output
    assert '<span class="tone-label">Action</span>' in output
    assert '<span class="tone-label">Watch</span>' in output
    assert '<span class="tone-label">Good</span>' in output


def test_partial_reports_show_a_banner_and_default_note():
    output = renderer.render_report(_presentation_model(partial=True))
    assert '<aside class="banner partial" role="status">' in output
    assert '<span class="chip warning">Partial data</span>' in output
    assert "Partial data: one or more source pulls were incomplete." in output
    assert "Data quality and methodology notes (1)" in output

    complete = renderer.render_report(_presentation_model())
    assert 'class="banner partial"' not in complete
    assert '<span class="chip good">Complete data</span>' in complete
    assert "Data quality and methodology notes" not in complete


def test_long_tables_collapse_but_keep_every_row():
    rows = [[f"row-{i:02d}", f"${i}.00"] for i in range(25)]
    section = {"title": "Rows", "columns": ["Name", "Cost"], "rows": rows}
    output = renderer.render_report(_presentation_model(sections=[section]))
    assert "Show 10 more rows" in output
    assert "25 rows" in output
    for name, _ in rows:
        assert f"<td>{name}</td>" in output
    assert output.index("row-14") < output.index("Show 10 more rows") < output.index("row-15")
    assert '<th scope="col" class="num">Cost</th>' in output

    short = renderer.render_report(
        _presentation_model(sections=[dict(section, rows=rows[:20])])
    )
    assert "more rows" not in short


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"tones": ["good"]}, "chart tones and values must have equal length"),
        ({"tones": ["good", "loud"]}, "chart.tones entries must be null or a valid tone"),
        ({"referenceValue": True}, "chart.referenceValue must be a number"),
        ({"referenceValue": "100"}, "chart.referenceValue must be a number"),
        ({"orientation": "diagonal"}, "chart.orientation must be vertical or horizontal"),
        ({"valueFormat": "euros"}, "chart.valueFormat must be currency, percent, or number"),
    ],
)
def test_chart_presentation_fields_are_validated(extra, message):
    chart = {"type": "bar", "label": "Cost (USD)", "labels": ["a", "b"], "values": [1, 2]}
    chart.update(extra)
    with pytest.raises(ValueError, match=re.escape(message)):
        renderer.render_report(_presentation_model(chart=chart))


def test_chart_presentation_fields_reach_the_script():
    chart = {
        "type": "bar", "label": "Percent of budget", "labels": ["a", "b"], "values": [50, 120],
        "tones": [None, "critical"], "referenceValue": 100, "referenceLabel": "Budget limit",
    }
    output = renderer.render_report(_presentation_model(chart=chart))
    assert "finopsReference" in output
    assert '"reference":100' in output
    assert '"format":"percent"' in output
    assert '"tones":[null,"critical"]' in output
    assert '"horizontal":false' in output


def test_budget_chart_marks_the_limit_and_over_budget_bars():
    chart = models.build_budget_status_model(_budgets(), **_context())["chart"]
    assert chart["referenceValue"] == 100
    assert chart["valueFormat"] == "percent"
    assert chart["tones"] == [
        "critical" if value >= 100 else None for value in chart["values"]
    ]
    assert "critical" in chart["tones"]


def test_monthly_chart_falls_back_to_kpi_status_without_owner_deltas():
    with_owners = models.build_monthly_review_model(_monthly(), **_context())["chart"]
    assert with_owners["label"] == "Month-over-month change by owner (USD)"
    assert set(with_owners["tones"]) <= {"warning", "good", None}

    data = _monthly()
    data["month_over_month"]["by_owner"] = []
    chart = models.build_monthly_review_model(data, **_context())["chart"]
    assert chart["label"] == "KPI status (count of KPIs)"
    assert chart["labels"] == ["Pass", "Warn", "Fail", "Unknown"]
    assert chart["values"] == [2, 1, 1, 1]
    assert "No data points for this period." not in renderer.render_report(
        models.build_monthly_review_model(data, **_context())
    )


def _contrast(foreground, background):
    def luminance(color):
        channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    high, low = sorted((luminance(foreground), luminance(background)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize(
    ("foreground", "background"),
    [
        ("text", "#ffffff"), ("muted", "#ffffff"), ("brand", "#ffffff"),
        ("#ffffff", "brand"), ("#ffffff", "brand_dark"),
        ("good", "#ffffff"), ("good", "good_bg"),
        ("warning", "#ffffff"), ("warning", "warning_bg"),
        ("critical", "#ffffff"), ("critical", "critical_bg"),
        ("muted", "neutral_bg"), ("muted", "good_bg"), ("muted", "warning_bg"),
        ("muted", "critical_bg"), ("muted", "info_bg"), ("brand_dark", "info_bg"),
        ("text", "canvas"), ("ink", "#ffffff"), ("ink", "canvas"), ("muted", "canvas"),
        ("#ffffff", "ink"),
    ],
)
def test_palette_text_pairs_meet_wcag_aa(foreground, background):
    fg = renderer.PALETTE.get(foreground, foreground)
    bg = renderer.PALETTE.get(background, background)
    assert _contrast(fg, bg) >= 4.5, f"{foreground} on {background}: {_contrast(fg, bg):.2f}"


def test_threshold_cells_stay_on_one_line():
    assert renderer._cell("\u2265 100.0%").startswith('<td class="num">')



def _skill(name, folder, filename):
    path = PATH.parents[1] / folder / filename
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_alloc = _skill("report_allocate", "finops-cost-allocation", "allocate.py")
_waste = _skill("report_waste", "finops-waste-finder", "waste.py")
_commit = _skill("report_commit", "finops-commitment-advisor", "commit.py")
_detect = _skill("report_detect", "finops-cost-anomaly-detection", "detect.py")
_AS_OF = __import__("datetime").date(2026, 8, 1)
_RG = "/subscriptions/sub/resourceGroups/managed/providers"


def _allocation():
    costs = {f"{_RG}/Microsoft.Compute/virtualMachines/vm{i}": 10.0 * i for i in range(1, 6)}
    tags = {
        f"{_RG}/Microsoft.Compute/virtualMachines/vm1": {"team": EVIL},
        f"{_RG}/Microsoft.Compute/virtualMachines/vm2": {"Team": "platform"},
        f"{_RG}/Microsoft.Compute/virtualMachines/vm3": {"team": "Platform"},
    }
    result = _alloc.allocate_costs(costs, tags)
    result["month_over_month"] = _alloc.month_over_month(
        costs, {k: v / 2 for k, v in costs.items()}, dimension_tags=tags
    )
    return result


def _waste_result():
    rows = [
        {
            "id": f"{_RG}/Microsoft.Network/publicIPAddresses/{EVIL}",
            "type": "microsoft.network/publicipaddresses",
            "sku": {"name": "Standard"},
            "properties": {},
        },
        {
            "id": f"{_RG}/Microsoft.Compute/disks/d1",
            "type": "microsoft.compute/disks",
            "sku": {"name": "Premium_LRS"},
            "properties": {"diskState": "Unattached", "diskSizeGB": 128},
        },
    ]
    return _waste.find_waste(rows, costs={rows[0]["id"]: 3.65}, as_of=_AS_OF)


def _commitments():
    rec = {
        "location": "eastus",
        "properties": {
            "subscriptionId": "sub",
            "resourceType": "virtualmachines",
            "skuName": EVIL,
            "scope": "Single",
            "lookBackPeriod": "Last30Days",
            "term": "P3Y",
            "recommendedQuantity": 1,
            "netSavings": 3600.0,
        },
    }
    return _commit.analyze_commitments(
        reservation_recommendations=[rec],
        currency="USD",
        as_of=_AS_OF,
        inventory_unavailable=["reservation", "savings_plan"],
    )


def _anomalies():
    start = _AS_OF - __import__("datetime").timedelta(days=31)
    items = []
    for offset in range(32):
        day = (start + __import__("datetime").timedelta(days=offset)).isoformat()
        items.append(
            {
                "date": day,
                "cost": 10.0 + (90.0 if offset == 30 else 0.0),
                "meterCategory": EVIL,
                "resourceGroup": "managed",
                "resourceId": f"{_RG}/Microsoft.Compute/virtualMachines/vm1",
            }
        )
    items.append(
        {
            "date": items[30]["date"],
            "cost": -5.0,
            "meterCategory": "Credit",
            "resourceGroup": "managed",
            "resourceId": "",
        }
    )
    daily = {}
    for item in items:
        if item["cost"] > 0:
            daily[item["date"]] = daily.get(item["date"], 0.0) + item["cost"]
    return {
        "date": items[30]["date"],
        "anomalies": _detect.detect_anomalies(items),
        "credits": _detect.summarize_credits(items),
        "daily": [{"date": d, "cost_usd": v} for d, v in sorted(daily.items())],
    }


NEW_ADAPTERS = [
    (models.build_cost_allocation_model, _allocation, "FinOps: Cost Allocation"),
    (models.build_waste_model, _waste_result, "FinOps: Waste Cleanup"),
    (models.build_commitment_model, _commitments, "FinOps: Commitments"),
    (models.build_cost_anomaly_model, _anomalies, "FinOps: Cost Anomalies"),
]


@pytest.mark.parametrize(("builder", "fixture", "title"), NEW_ADAPTERS)
def test_new_adapters_are_deterministic_escaped_and_titled(builder, fixture, title):
    original = builder(fixture(), **_context())
    reordered = builder(_reverse_lists(fixture()), **_context())
    output = renderer.render_report(original)

    assert original["title"] == title
    assert _digest(original) == _digest(reordered)
    assert output == renderer.render_report(reordered)
    assert output.startswith("<!doctype html>")
    assert _contains_exact(original, EVIL)
    assert EVIL not in output
    assert "&lt;script&gt;" in output


@pytest.mark.parametrize(
    ("builder", "empty"),
    [
        (models.build_cost_allocation_model, lambda: _alloc.allocate_costs({}, {})),
        (models.build_waste_model, lambda: _waste.find_waste([], as_of=_AS_OF)),
        (models.build_commitment_model, lambda: _commit.analyze_commitments(as_of=_AS_OF)),
        (models.build_cost_anomaly_model, lambda: []),
    ],
)
def test_new_adapters_render_empty_states(builder, empty):
    model = builder(empty(), refreshed_at=REFRESHED_AT)
    output = renderer.render_report(model)

    assert output.startswith("<!doctype html>")
    assert 'class="empty"' in output


def test_commitment_model_flags_unavailable_inventory_as_partial():
    model = models.build_commitment_model(_commitments(), refreshed_at=REFRESHED_AT)
    metrics = {m["label"]: m["value"] for m in model["metrics"]}

    assert model["partial"] is True
    assert metrics["Active commitments"] == "unknown"
    assert any("inventory unavailable" in w for w in model["warnings"])


def test_allocation_model_keeps_unallocated_and_total_rows():
    model = models.build_cost_allocation_model(_allocation(), refreshed_at=REFRESHED_AT)
    showback = model["sections"][0]["rows"]
    labels = [row[0] for row in showback]

    assert labels[-1] == "Total"
    assert any("unallocated" in label.lower() for label in labels)
    assert showback[-1][3] == "$150.00"


def test_anomaly_model_reports_spike_and_credit_separately():
    model = models.build_cost_anomaly_model(_anomalies(), refreshed_at=REFRESHED_AT)
    metrics = {m["label"]: m["value"] for m in model["metrics"]}

    assert metrics["Spikes and new spend"] != "0"
    assert metrics["Credits and refunds"] == "$5.00"
    assert model["chart"]["type"] == "line"
    assert len(model["chart"]["labels"]) == 32


def test_scope_coverage_accepts_filter_result_and_waste_shows_short_names():
    result = _waste_result()
    coverage = [{
        "scope": "/subscriptions/s",
        "status": "complete",
        "included_count": 10,
        "excluded_count": 0,
        "unattributed_count": 1,
        "included_cost_usd": 1131.5,
        "attribution_coverage_pct": 99.82,
        "included": [{}] * 10,
    }]
    model = models.build_waste_model(result, **{**_context(), "scope_coverage": coverage})
    section = next(s for s in model["sections"] if s["title"] == "Scope coverage")
    assert section["columns"][5:7] == ["Cost", "Attribution"]
    assert section["rows"][0][2:7] == ["10", "0", "1", "$1,131.50", "99.8%"]
    findings = model["sections"][0]
    assert findings["columns"][:2] == ["Resource", "Resource group"]
    assert all("/" not in row[0] for row in findings["rows"])


def test_display_resource_shortens_arm_ids_only():
    rid = "/subscriptions/s/resourceGroups/rg-a/providers/Microsoft.App/agents/agent-1"
    assert models._display_resource(rid) == "agent-1 (rg-a)"
    assert models._display_resource("Virtual WAN") == "Virtual WAN"


def test_case_canonicalizer_prefers_common_mixed_case_spelling():
    name = models._case_canonicalizer(["Microsoft.Compute", "microsoft.compute", "Microsoft.Compute", "RG-A", "rg-a"])
    assert name("MICROSOFT.COMPUTE") == "Microsoft.Compute"
    assert name("RG-A") == "rg-a"  # tie: deterministic spelling
    assert name("other") == "other"

def _metric_band(count):
    return [{"label": f"M{i}", "value": str(i)} for i in range(count)]


def test_metrics_render_spark_delta_and_balanced_band():
    model = _presentation_model(
        metrics=[
            {"label": "Spend", "value": "$3.00", "spark": [1, 3, 2], "delta": "+5% vs prior", "deltaTone": "warning"},
            *_metric_band(7),
        ]
    )
    output = renderer.render_report(model)
    assert '<svg class="spark neutral"' in output
    assert 'aria-label="Trend across 3 points"' in output
    assert '<div class="metric-delta warning">+5% vs prior</div>' in output
    assert 'class="kpis kpis-4"' in output
    assert 'class="kpis kpis-5"' in renderer.render_report(_presentation_model(metrics=_metric_band(5)))
    assert 'class="kpis kpis-3"' in renderer.render_report(_presentation_model(metrics=_metric_band(6)))


@pytest.mark.parametrize(
    ("count", "columns", "span"),
    [(7, 4, 2), (9, 5, 2), (11, 6, 2), (13, 6, 6), (8, 4, None), (5, 5, None)],
)
def test_metric_band_last_card_fills_short_final_row(count, columns, span):
    output = renderer.render_report(_presentation_model(metrics=_metric_band(count)))
    assert f'class="kpis kpis-{columns}"' in output
    spans = re.findall(r'class="metric neutral span-(\d)"', output)
    assert spans == ([] if span is None else [str(span)])
    if span is not None:
        assert re.search(rf'class="metric neutral span-{span}">.*?<span>M{count - 1}</span>', output)
        assert f".metric.span-{span} {{ grid-column:span {span}; }}" in output


@pytest.mark.parametrize(
    ("metric", "message"),
    [
        ({"spark": [1]}, "metrics[0].spark must hold at least two finite numbers"),
        ({"spark": [1, "x"]}, "metrics[0].spark must hold at least two finite numbers"),
        ({"deltaTone": "loud"}, "metrics[0].deltaTone is invalid"),
    ],
)
def test_metric_presentation_fields_are_validated(metric, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        renderer.render_report(_presentation_model(metrics=[dict({"label": "A", "value": "1"}, **metric)]))


def _table_section(title, **extra):
    return dict(
        {"title": title, "columns": ["Name", "Cost"], "rows": [["a", "$100.00"], ["b", "$25.00"], ["c", "—"]]},
        **extra,
    )


def test_half_sections_pair_and_a_lone_half_spans_the_row():
    output = renderer.render_report(
        _presentation_model(
            sections=[
                _table_section("One", layout="half"),
                _table_section("Two", layout="half"),
                _table_section("Three", layout="half"),
            ]
        )
    )
    assert output.count('<section class="card half">') == 2
    assert output.count('<section class="card full">') == 1
    with pytest.raises(ValueError, match=re.escape("sections[0].layout must be full or half")):
        renderer.render_report(_presentation_model(sections=[_table_section("X", layout="third")]))


def test_bar_column_scales_to_peak_and_keeps_cell_text():
    output = renderer.render_report(
        _presentation_model(sections=[_table_section("Costs", barColumn="Cost")])
    )
    assert '<span class="cell-bar" style="width:100.0%"></span></span><span class="cell-value">$100.00</span>' in output
    assert '<span class="cell-bar" style="width:25.0%"></span></span><span class="cell-value">$25.00</span>' in output
    assert output.count('class="num has-bar"') == 2
    with pytest.raises(ValueError, match=re.escape("sections[0].barColumn must name a column")):
        renderer.render_report(_presentation_model(sections=[_table_section("X", barColumn="Nope")]))


def test_totals_render_in_footer_and_must_match_columns():
    output = renderer.render_report(
        _presentation_model(sections=[_table_section("Costs", totals=["Total", "$125.00"])])
    )
    assert '<tfoot><tr class="totals">' in output
    assert "$125.00" in output.split("<tfoot>", 1)[1]
    with pytest.raises(ValueError, match=re.escape("sections[0].totals must match columns")):
        renderer.render_report(_presentation_model(sections=[_table_section("X", totals=["Total"])]))


def test_extra_charts_validate_series_and_honor_doughnut_tones():
    donut = {
        "type": "doughnut", "label": "Coverage", "labels": ["Allocated", "Unallocated"],
        "values": [90, 10], "tones": ["good", "warning"], "centerLabel": "Unallocated", "centerValue": "10%",
    }
    output = renderer.render_report(_presentation_model(charts=[donut]))
    assert f'style="background:{renderer.CHART_PALETTE["good"]}"' in output
    assert f'style="background:{renderer.CHART_PALETTE["warning"]}"' in output
    assert '<span class="legend-share">10.0%</span>' in output
    assert "cd.tones && cd.tones[i]" in output

    stacked = {
        "type": "bar", "label": "Usage", "labels": ["a", "b"], "stacked": True,
        "series": [{"label": "Covered", "values": [1, 2], "tone": "good"}, {"label": "On-demand", "values": [3, 4]}],
    }
    assert '"stacked":true' in renderer.render_report(_presentation_model(charts=[stacked]))
    for bad, message in [
        (dict(stacked, series=[{"label": "X", "values": [1]}]), "chart series values and labels must have equal length"),
        (dict(donut, series=stacked["series"]), "chart.series is not supported for doughnut charts"),
    ]:
        with pytest.raises(ValueError, match=re.escape(message)):
            renderer.render_report(_presentation_model(charts=[bad]))


def test_allocation_and_commitment_models_add_dashboard_visuals():
    allocation = models.build_cost_allocation_model(_allocation(), **_context())
    assert allocation["chart"]["tones"][-1] == "warning"
    assert allocation["chart"]["labels"][-1] == "(unallocated)"
    assert [c["title"] for c in allocation["charts"]] == ["Allocation coverage"]
    assert allocation["charts"][0]["tones"] == ["good", "warning"]

    usage = [
        {"Cost": 70, "ChargeType": "Usage", "PricingModel": "Reservation", "MeterCategory": "Virtual Machines"},
        {"Cost": 30, "ChargeType": "Usage", "PricingModel": "OnDemand", "MeterCategory": "Virtual Machines"},
        {"Cost": 50, "ChargeType": "Usage", "PricingModel": "OnDemand", "MeterCategory": "SQL Database"},
    ]
    single = _commit.analyze_commitments(usage_rows=usage[:2], currency="USD", as_of=_AS_OF)
    assert "charts" not in models.build_commitment_model(single, **_context())
    result = _commit.analyze_commitments(usage_rows=usage, currency="USD", as_of=_AS_OF)
    coverage = models.build_commitment_model(result, **_context())["charts"][0]
    assert coverage["labels"] == ["SQL Database", "Virtual Machines"]
    assert coverage["series"][0]["values"] == [0.0, 70.0]
    assert coverage["series"][1]["values"] == [50.0, 30.0]
    assert coverage["stacked"] is True
    assert [s["label"] for s in coverage["series"]] == ["Covered", "On-demand"]


def test_executive_value_adapter_flags_missing_inputs_and_escapes_decisions():
    empty = models.build_executive_value_model({"quarter": "2026-Q3"}, refreshed_at=REFRESHED_AT)
    output = renderer.render_report(empty)
    assert empty["title"] == "FinOps: Executive Value"
    assert any("Realized-savings ledger was not supplied" in w for w in empty["warnings"])
    assert "class=\"empty\"" in output

    model = models.build_executive_value_model(
        {"quarter": "2026-Q3", "decisions": [{"title": EVIL, "impact_usd": 1000}]},
        **_context(),
    )
    output = renderer.render_report(model)
    assert _contains_exact(model, EVIL)
    assert EVIL not in output
    with pytest.raises(ValueError):
        models.build_executive_value_model(
            {"quarter": "2026-Q3", "ledger_records": ["not-a-ledger-line"]},
            refreshed_at=REFRESHED_AT,
        )

# --- Optional sections fed by real skill output -----------------------------------------------

SKILLS_DIR = PATH.parents[1]


def _load_skill(folder, module):
    path = SKILLS_DIR / folder / f"{module}.py"
    spec = importlib.util.spec_from_file_location(f"finops_{module}_for_renderer", path)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def _section(model, title):
    return next((s for s in model["sections"] if s["title"] == title), None)


def test_new_sections_are_absent_without_new_data_and_precede_coverage():
    plain = models.build_commitment_model({}, refreshed_at=REFRESHED_AT)
    assert _section(plain, "MACC burn-down") is None
    with_macc = models.build_commitment_model(
        {"macc": {"available": False, "unavailable_reason": "403 Forbidden"}},
        refreshed_at=REFRESHED_AT,
        scope_coverage=[{"scope": SCOPE, "status": "included"}],
    )
    card = next(m for m in with_macc["metrics"] if m["label"] == "MACC burn-down")
    assert (card["value"], card["detail"]) == ("Not available", "403 Forbidden")
    assert with_macc["sections"][-1]["title"] == "Scope coverage"
    assert not any(m["label"].startswith("MACC") for m in plain["metrics"])


def test_macc_section_renders_real_analyze_macc_output():
    commit = _load_skill("finops-commitment-advisor", "commit")
    from datetime import date

    lot = {
        "id": "/providers/Microsoft.Billing/billingAccounts/1/providers/Microsoft.Consumption/lots/G1",
        "name": "G1",
        "properties": {
            "source": "ConsumptionCommitment", "status": "Active",
            "startDate": "2025-01-01T00:00:00Z", "expirationDate": "2025-12-31T00:00:00Z",
            "purchasedDate": "2024-12-15T00:00:00Z",
            "originalAmount": {"currency": "USD", "value": 120000.0},
            "closedBalance": {"currency": "USD", "value": 60000.0},
        },
    }
    macc = commit.analyze_macc([lot], [], as_of=date(2025, 6, 15))
    model = models.build_commitment_model(
        {"macc": macc}, refreshed_at=REFRESHED_AT,
        scope_coverage=[{"scope": SCOPE, "status": "included"}])
    card = next(m for m in model["metrics"] if m["label"] == "MACC remaining")
    assert card["value"] == "$60,000.00" and card["tone"] == "good"
    assert [c["title"] for c in model["charts"]][-2:] == ["MACC consumed vs remaining", "MACC burn pace"]
    lots = _section(model, "MACC burn-down")
    assert lots["rows"][0][:4] == ["G1", "2025-12-31", "$120,000.00", "$60,000.00"]
    assert model["sections"][-1]["title"] == "Scope coverage"
    renderer.render_report(model)


def test_anomaly_lifecycle_sections_render_real_track_lifecycle_output():
    lifecycle = _load_skill("finops-cost-anomaly-detection", "lifecycle")
    from datetime import date

    detection = {"dimension": "resourceId", "value": "/r/vm1", "date": "2026-08-06", "kind": "spike",
                 "direction": "up", "current_usd": 100.0, "impact_usd": 90.0, "sustained": False}
    out = lifecycle.track_lifecycle([detection], [], scope=SCOPE, today=date(2026, 8, 6),
                                    now="2026-08-07T06:00:00Z")
    model = models.build_cost_anomaly_model(
        {"date": "2026-08-06", "anomalies": out["anomalies"], "lifecycle": out},
        refreshed_at=REFRESHED_AT,
    )
    card = next(m for m in model["metrics"] if m["label"] == "Unresolved anomalies")
    assert card["value"] == "1" and card["tone"] == "critical"
    assert "1 new" in card["detail"]
    renderer.render_report(model)
    open_rows = _section(model, "Open and recently resolved anomalies")["rows"]
    assert open_rows[0][0] == out["records"][0]["id"] and open_rows[0][1] == "new"


def test_marketplace_section_renders_real_marketplace_spend_output():
    allocate = _load_skill("finops-cost-allocation", "allocate")
    rows = [
        {"resourceId": "/subscriptions/s/resourceGroups/rg/providers/x/y/saas1", "costInUSD": 40.0,
         "publisherType": "Marketplace", "publisherName": "Contoso", "planName": "pro",
         "productOrderName": "Contoso SaaS", "chargeType": "Usage"},
        {"resourceId": "/subscriptions/s/resourceGroups/rg/providers/x/y/vm1", "costInUSD": 60.0,
         "publisherType": "Azure", "publisherName": "Microsoft", "chargeType": "Usage"},
    ]
    market = allocate.marketplace_spend(rows)
    result = allocate.allocate_costs({r["resourceId"]: r["costInUSD"] for r in rows}, {})
    result["marketplace"] = market
    model = models.build_cost_allocation_model(result, refreshed_at=REFRESHED_AT)
    section = _section(model, "Licensing & SaaS (Marketplace) spend")
    assert [row[0] for row in section["rows"]] == ["Contoso"]
    assert "$40.00" in section["description"]


def test_storage_review_section_lists_only_storage_findings():
    finding = {
        "resourceId": "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Storage/storageAccounts/logs",
        "resourceType": "microsoft.storage/storageaccounts", "kind": "review",
        "reason": "Hot data rarely read", "recommendedAction": "Move to Cool",
        "storage": {"category": "storage-tiering", "currentTier": "Hot", "recommendedTier": "Cool",
                    "hotCapacityGB": 1000, "netMonthlySavings": 8.5},
    }
    model = models.build_waste_model({"findings": [finding]}, refreshed_at=REFRESHED_AT)
    rows = _section(model, "Storage tier and lifecycle review")["rows"]
    assert rows == [["logs", "tiering", "Hot → Cool, 1000 GB hot", "$8.50", "Move to Cool"]]
    assert _section(models.build_waste_model({"findings": []}, refreshed_at=REFRESHED_AT),
                    "Storage tier and lifecycle review") is None


def test_doughnut_legend_swatches_match_the_slice_colors():
    """The HTML legend and the canvas slices must use the same color for every tone."""
    tones = ["good", "warning", "critical", "neutral"]
    donut = {"type": "doughnut", "label": "Status", "labels": [t.title() for t in tones],
             "values": [4, 3, 2, 1], "tones": tones}
    output = renderer.render_report(_presentation_model(charts=[donut]))
    payload = json.loads(re.search(r"const report = (\{.*\});$", output, re.M).group(1))
    swatches = re.findall(r'class="swatch" style="background:(#[0-9a-f]{6})"', output)
    assert swatches == [payload["palette"][tone] for tone in tones]
    assert payload["palette"] == renderer.CHART_PALETTE


def _optimization_with_anomalies(rows):
    result = _optimization()
    result["anomalies"] = {"count": len(rows), "top_impact_usd": rows[0]["impact_usd"], "top": rows}
    return result


def _anomaly(dimension, value, impact):
    return {"kind": "spike", "dimension": dimension, "value": value, "current_usd": impact + 10,
            "baseline_mean_usd": 10, "impact_usd": impact}


def _anomaly_chart(model):
    return next((c for c in model.get("charts") or [] if c["label"] == "Anomaly impact (USD)"), None)


def test_optimization_anomaly_chart_draws_one_change_once():
    rid = "/subscriptions/s/resourceGroups/rg-ai/providers/Microsoft.CognitiveServices/accounts/aoai"
    same_change = [
        _anomaly("meterCategory", "Azure OpenAI", 90),
        _anomaly("resourceGroup", "rg-ai", 90),
        _anomaly("resourceId", rid, 90),
    ]
    model = models.build_cost_optimization_model(
        _optimization_with_anomalies(same_change), refreshed_at=REFRESHED_AT)
    # One change seen at three levels is one bar, and a one-bar chart is not drawn.
    assert _anomaly_chart(model) is None
    assert len(_section(model, "Cost anomalies")["rows"]) == 3


def test_optimization_anomaly_chart_uses_the_dimension_with_the_most_impact():
    base = "/subscriptions/s/resourceGroups/rg-ai/providers/Microsoft.Compute/virtualMachines/"
    rows = [
        _anomaly("meterCategory", "Virtual Machines", 90),
        _anomaly("resourceGroup", "rg-ai", 90),
        _anomaly("resourceId", base + "vm-a", 60),
        _anomaly("resourceId", base + "vm-b", 30),
    ]
    chart = _anomaly_chart(models.build_cost_optimization_model(
        _optimization_with_anomalies(rows), refreshed_at=REFRESHED_AT))
    # All three dimensions explain $90; the tie goes to the most specific one.
    assert chart["title"] == "Anomaly impact by resource (USD)"
    assert chart["labels"] == ["vm-a", "vm-b"]
    assert chart["values"] == [60.0, 30.0]

    rows = [_anomaly("meterCategory", "Virtual Machines", 90), _anomaly("meterCategory", "Storage", 40),
            _anomaly("resourceId", base + "vm-a", 60)]
    chart = _anomaly_chart(models.build_cost_optimization_model(
        _optimization_with_anomalies(rows), refreshed_at=REFRESHED_AT))
    assert chart["title"] == "Anomaly impact by service (USD)"
    assert chart["labels"] == ["Virtual Machines", "Storage"]


# ---- v0.4.4: budget report shows unknown amounts and never mixes budget periods ----------------


_BUDGET_AS_OF = __import__("datetime").date(2026, 7, 15)


def _budget_row(name, amount, current, *, grain="Monthly", subscription="s1", forecast=None):
    props = {"amount": amount, "timeGrain": grain,
             "currentSpend": {"amount": current, "unit": "USD"}}
    if forecast is not None:
        props["forecastSpend"] = {"amount": forecast, "unit": "USD"}
    return {"name": name, "properties": props,
            "id": f"/subscriptions/{subscription}/providers/Microsoft.Consumption/budgets/{name}"}


def test_budget_report_keeps_other_periods_and_unreadable_amounts_out_of_the_total():
    budget = _load_skill("finops-budget-governance", "budget")
    result = budget.evaluate_budgets(
        [_budget_row("monthly", 1000.0, 600.0, forecast=900.0),
         _budget_row("annual", 12000.0, 6600.0, grain="Annually", forecast=11500.0),
         _budget_row("broken", None, 99999.0, subscription="s2")],
        as_of=_BUDGET_AS_OF,
    )
    model = models.build_budget_status_model(result, **_context())
    metrics = {m["label"]: m for m in model["metrics"]}
    assert metrics["Portfolio budget"]["value"] == "$1,000.00"
    assert metrics["Current spend"]["value"] == "$600.00"
    assert metrics["Portfolio budget"]["detail"] == (
        "Monthly budgets only; 1 budget on another period shown below"
    )
    assert metrics["Portfolio states"]["detail"].endswith("1 with no readable amount")
    statuses = {cell for section in model["sections"] for row in section["rows"] for cell in row}
    assert {"unknown", "on_track"} <= statuses
    renderer.render_report(model)


def test_budget_report_renders_when_no_budget_has_a_readable_amount():
    budget = _load_skill("finops-budget-governance", "budget")
    result = budget.evaluate_budgets([_budget_row("broken", None, 500.0)], as_of=_BUDGET_AS_OF)
    model = models.build_budget_status_model(result, **_context())
    assert {m["label"]: m["value"] for m in model["metrics"]}["Portfolio budget"] == "—"
    renderer.render_report(model)


def test_budget_report_shows_the_management_group_overlap_warning():
    budget = _load_skill("finops-budget-governance", "budget")
    group = _budget_row("mg", 5000.0, 3000.0, forecast=4500.0)
    group["id"] = ("/providers/Microsoft.Management/managementGroups/corp"
                   "/providers/Microsoft.Consumption/budgets/mg")
    result = budget.evaluate_budgets([group, _budget_row("sub", 1000.0, 600.0, forecast=900.0)],
                                     as_of=_BUDGET_AS_OF)
    model = models.build_budget_status_model(result, **_context())
    assert any("management_group_subscriptions" in w for w in model["warnings"])
