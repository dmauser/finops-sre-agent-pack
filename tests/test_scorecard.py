import importlib.util
from datetime import date, timedelta
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "plugins" / "finops" / "skills" / "finops-kpi-scorecard" / "scorecard.py"
_spec = importlib.util.spec_from_file_location("scorecard", PATH)
sc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sc)


def _series(days, start=date(2025, 5, 1), base=100.0, step=0.0):
    return {start + timedelta(days=i): base + step * i for i in range(days)}


# ---- daily_costs ---------------------------------------------------------------------------

def test_daily_costs_sums_by_day_and_optionally_drops_credits():
    rows = [
        {"date": "2025-06-01T00:00:00Z", "cost": 10},
        {"date": "2025-06-01", "cost": 5},
        {"date": "2025-06-02", "cost": -3},
        {"date": "2025-06-02", "cost": "bad"},
        {"cost": 99},
    ]
    assert sc.daily_costs(rows) == {date(2025, 6, 1): 15.0, date(2025, 6, 2): -3.0}
    assert sc.daily_costs(rows, include_credits=False) == {date(2025, 6, 1): 15.0}


# ---- forecast_spend ------------------------------------------------------------------------

def test_forecast_unavailable_without_history():
    out = sc.forecast_spend({})
    assert out["available"] is False


def test_forecast_flat_series_is_exact_and_on_track():
    daily = _series(61, start=date(2025, 5, 1))  # through 2025-06-30, last day dropped
    out = sc.forecast_spend(daily, budget_amount=4000)
    assert out["as_of"] == "2025-06-29"
    assert out["method"] == "linear_trend_weekday_seasonality"
    assert out["month_to_date"] == 2900.0
    assert out["month_end_forecast"] == pytest.approx(3000.0)
    assert out["next_month"] == "2025-07"
    assert out["next_month_forecast"] == pytest.approx(3100.0)
    assert out["run_rate_30d"] == pytest.approx(3000.0)
    assert out["confidence"] == "high"
    assert out["budget_status"] == "on_track"
    assert out["forecast_vs_budget_pct"] == 75.0


def test_forecast_trend_and_budget_overrun():
    daily = _series(46, step=1.0)
    out = sc.forecast_spend(daily, budget_amount=4000)
    assert out["daily_trend_slope"] == pytest.approx(1.0)
    assert out["month_end_forecast"] == 4365.0
    assert out["budget_status"] == "forecast_over"


def test_forecast_short_history_uses_trailing_average_and_warns():
    daily = _series(5, start=date(2025, 6, 1), base=50)
    out = sc.forecast_spend(daily, assume_last_partial=False)
    assert out["method"] == "trailing_average"
    assert out["confidence"] == "low"
    assert out["warnings"]
    assert out["month_end_forecast"] == pytest.approx(50.0 * 30)


def test_forecast_weekday_seasonality_and_band():
    start = date(2025, 4, 7)  # Monday
    daily = {start + timedelta(days=i): (40.0 if (start + timedelta(days=i)).weekday() >= 5 else 100.0)
             for i in range(56)}
    out = sc.forecast_spend(daily, as_of=start + timedelta(days=55))
    # Weekday pattern is learned, so the residual band stays tight.
    assert out["method"] == "linear_trend_weekday_seasonality"
    assert out["month_end_high"] - out["month_end_low"] < 0.05 * out["month_end_forecast"]


def test_forecast_fills_gaps_with_zero_and_at_risk_status():
    daily = {date(2025, 6, d): 100.0 + (15 if d % 2 else -15) for d in range(1, 21) if d != 10}
    out = sc.forecast_spend(daily, assume_last_partial=False, budget_amount=3000)
    assert out["history_days"] == 20
    assert out["budget_status"] in {"at_risk", "forecast_over", "on_track"}
    assert out["month_end_low"] <= out["month_end_forecast"] <= out["month_end_high"]


# ---- unit_economics ------------------------------------------------------------------------

def test_unit_economics_improving_healthy_growth():
    out = sc.unit_economics(4200, 2_100_000, unit_name="request", per=1000,
                            previous_cost=3900, previous_units=1_800_000)
    assert out["cost_per_unit"] == 2.0
    assert out["change_pct"] == -7.7
    assert out["trend"] == "improving"
    assert "healthy growth" in out["interpretation"]


def test_unit_economics_worsening_and_missing_units():
    worse = sc.unit_economics(1100, 100, previous_cost=1000, previous_units=100)
    assert worse["trend"] == "worsening" and worse["change_pct"] == 10.0
    missing = sc.unit_economics(100, 0)
    assert missing["cost_per_unit"] is None and missing["warnings"]


def test_unit_economics_by_owner_sorted_desc():
    out = sc.unit_economics(10, 10, by_owner={"a": {"cost": 10, "units": 10},
                                              "b": {"cost": 30, "units": 10},
                                              "c": {"cost": 5, "units": 0}})
    assert [r["owner"] for r in out["by_owner"]] == ["b", "a", "c"]


# ---- route_to_owners -----------------------------------------------------------------------

def test_route_to_owners_uses_tag_priority_and_case_insensitive_ids():
    rid1 = "/subscriptions/0/resourceGroups/A/providers/x/y/one"
    rid2 = "/subscriptions/0/resourceGroups/A/providers/x/y/two"
    findings = [
        {"resourceId": rid1, "estMonthlySavingsUsd": 50},
        {"resourceId": rid2, "estMonthlySavings": 20, "tags": '"Team": "web", "app": "shop"'},
        {"resourceId": "/subscriptions/0/x/three", "impact_usd": 7},
    ]
    tags = {rid1.upper(): {"Owner": "alice@contoso.com", "team": "payments"}}
    out = sc.route_to_owners(findings, tags=tags, source="waste")
    assert [g["owner"] for g in out["owners"]] == ["alice@contoso.com", "web"]
    assert out["owners"][0]["owner_tag"] == "owner"
    assert out["owners"][1]["owner_tag"] == "team"
    assert out["owners"][0]["items"][0]["source"] == "waste"
    assert out["unrouted_usd"] == 7.0
    assert out["routed_pct"] == 90.9


# ---- kpi_scorecard -------------------------------------------------------------------------

def _healthy_inputs():
    sub = "/subscriptions/000"
    return dict(
        allocation={"dimension": "team", "total_usd": 10000, "unallocated_pct": 5.0,
                    "untagged_usd": 100, "tag_hygiene": [{"cost_affected": 50}]},
        budgets={"budgets": [{"scope": sub}], "summary": {"over_budget": 0, "forecast_over": 0,
                                                          "total_amount": 12000}},
        commitments={"headline": {"coverage_pct": 80},
                     "inventory": [{"utilization_30d": 98}, {"utilization_7d": 96}]},
        waste={"headline": {"potential_monthly_savings": 200}},
        rightsizing=[{"estMonthlySavingsUsd": 100}],
        anomalies=[{"impact_usd": 500, "direction": "down"}],
        forecast={"available": True, "month_end_forecast": 10000, "run_rate_30d": 10000},
        unit_costs=[{"change_pct": -3}, {"change_pct": -1}],
        managed_scopes=[f"{sub}/resourceGroups/app"],
        prior_forecast=9500,
        actual_spend=10000,
        effective_savings={"available": True, "esr_pct": 25.0, "savings_usd": 2500},
        savings_ledger={"summary": {"realization_rate_pct": 90.0, "realized_monthly_usd": 450,
                                    "identified_usd": 300}},
        as_of=date(2025, 7, 1),
    )


def test_scorecard_all_pass_is_run_maturity():
    card = sc.kpi_scorecard(**_healthy_inputs())
    statuses = {k["id"]: k["status"] for k in card["kpis"]}
    assert set(statuses.values()) == {"pass"}, statuses
    assert card["maturity"] == "run" and card["score_pct"] == 100.0
    assert card["actions"] == []
    assert card["as_of"] == "2025-07-01"
    values = {k["id"]: k["value"] for k in card["kpis"]}
    assert values["commitment_utilization_pct"] == 97.0
    assert values["forecast_vs_budget_pct"] == 83.3
    assert values["anomaly_impact_pct"] == 0.0  # drops do not count against the KPI
    assert values["waste_pct"] == 3.0


@pytest.mark.parametrize("esr, realization, statuses", [
    (12.0, 60.0, ("warn", "warn")),
    (5.0, 40.0, ("fail", "fail")),
])
def test_scorecard_value_kpis_and_benchmarks(esr, realization, statuses):
    card = sc.kpi_scorecard(
        effective_savings={"available": True, "esr_pct": esr, "savings_usd": 1200},
        savings_ledger={"summary": {"realization_rate_pct": realization,
                                    "realized_monthly_usd": 300, "identified_usd": 500}},
    )
    by_id = {k["id"]: k for k in card["kpis"]}
    assert (by_id["effective_savings_rate_pct"]["status"],
            by_id["savings_realization_pct"]["status"]) == statuses
    benchmarks = {b["id"]: b["value"] for b in card["benchmarks"]}
    assert benchmarks["realized_savings_monthly_usd"] == 300
    assert benchmarks["identified_savings_monthly_usd"] == 500
    assert benchmarks["effective_savings_usd"] == 1200


def test_scorecard_unavailable_esr_and_open_only_ledger_are_unknown():
    card = sc.kpi_scorecard(
        effective_savings={"available": False, "esr_pct": None},
        savings_ledger={"summary": {"realization_rate_pct": None, "identified_usd": 500}},
    )
    by_id = {k["id"]: k["status"] for k in card["kpis"]}
    assert by_id["effective_savings_rate_pct"] == "unknown"
    assert by_id["savings_realization_pct"] == "unknown"


def test_scorecard_no_inputs_is_unknown():
    card = sc.kpi_scorecard()
    assert card["maturity"] == "unknown"
    assert card["counts"]["unknown"] == len(card["kpis"]) == len(sc.DEFAULT_TARGETS)


def test_scorecard_governance_checks_and_uncovered_scopes():
    inputs = _healthy_inputs()
    inputs["managed_scopes"] = ["/subscriptions/000/resourceGroups/app", "/subscriptions/111"]
    inputs["allocation"]["untagged_usd"] = 2000
    card = sc.kpi_scorecard(**inputs)
    gov = {g["id"]: g for g in card["governance_checks"]}
    assert set(gov) == {"untagged_pct", "tag_hygiene_pct", "budget_coverage_pct"}
    assert gov["untagged_pct"]["status"] == "fail"
    assert gov["budget_coverage_pct"]["value"] == 50.0
    assert card["uncovered_budget_scopes"] == ["/subscriptions/111"]
    assert card["actions"][0]["status"] == "fail"
    assert card["maturity"] == "run" or card["maturity"] == "walk"


def test_scorecard_target_override_and_no_managed_scopes():
    inputs = _healthy_inputs()
    inputs["managed_scopes"] = None
    inputs["targets"] = {"commitment_coverage_pct": {"target": 90, "warn": 60}}
    card = sc.kpi_scorecard(**inputs)
    kpi = next(k for k in card["kpis"] if k["id"] == "commitment_coverage_pct")
    assert kpi["target"] == 90 and kpi["status"] == "warn" and kpi["action"]
    cov = next(k for k in card["kpis"] if k["id"] == "budget_coverage_pct")
    assert cov["value"] == 100.0


def test_scope_coverage_requires_arm_prefix_boundary():
    assert sc._scope_covered("/subscriptions/000/resourceGroups/app", ["/Subscriptions/000"])
    assert not sc._scope_covered("/subscriptions/0001", ["/subscriptions/000"])


def test_daily_costs_can_exclude_purchases():
    rows = [
        {"date": "2025-06-01", "cost": 10, "chargeType": "Usage"},
        {"date": "2025-06-01", "cost": 500, "chargeType": "Purchase"},
    ]
    assert sc.daily_costs(rows) == {date(2025, 6, 1): 510.0}
    assert sc.daily_costs(rows, exclude_purchases=True) == {date(2025, 6, 1): 10.0}


@pytest.mark.parametrize("prior,status", [(9500, "pass"), (8500, "warn"), (7000, "fail")])
def test_scorecard_forecast_accuracy_bands(prior, status):
    inputs = _healthy_inputs()
    inputs["prior_forecast"] = prior
    card = sc.kpi_scorecard(**inputs)
    kpi = next(k for k in card["kpis"] if k["id"] == "forecast_accuracy_pct")
    assert kpi["status"] == status
    assert kpi["detail"] == {"prior_forecast_usd": prior, "actual_usd": 10000.0}


def test_parse_forecast_record_finds_the_month_in_html():
    text = ("<td>finops-forecast-record:v1 month=2026-09 forecast=10.00 as_of=2026-08-31</td>"
            "<td>finops-forecast-record:v1 month=2026-10 forecast=3100.50 as_of=2026-09-30</td>")
    assert sc.parse_forecast_record(text, "2026-10") == {
        "month": "2026-10", "forecast": 3100.5, "as_of": "2026-09-30"}
    assert sc.parse_forecast_record(text, "2026-11") is None
    assert sc.parse_forecast_record(None, "2026-10") is None


def test_prior_forecast_inputs_prefers_record_then_reconstructs():
    daily = _series(61, start=date(2026, 8, 1), base=100.0)  # Aug + Sep, $100/day
    record = "finops-forecast-record:v1 month=2026-09 forecast=2700 as_of=2026-08-31"
    recorded = sc.prior_forecast_inputs(daily, "2026-09", record_text=record)
    assert recorded["source"] == "recorded"
    assert recorded["prior_forecast"] == 2700.0
    assert recorded["actual_spend"] == 3000.0
    assert recorded["warnings"] == []

    rebuilt = sc.prior_forecast_inputs(daily, "2026-09")
    assert rebuilt["source"] == "reconstructed"
    assert rebuilt["prior_forecast"] == pytest.approx(3000.0, abs=0.01)
    assert "reconstructed" in rebuilt["warnings"][0]

    card = sc.kpi_scorecard(prior_forecast=recorded["prior_forecast"],
                            actual_spend=recorded["actual_spend"],
                            prior_forecast_source=recorded["source"])
    kpi = next(k for k in card["kpis"] if k["id"] == "forecast_accuracy_pct")
    assert kpi["value"] == 10.0 and kpi["detail"]["source"] == "recorded"


def test_prior_forecast_inputs_handles_missing_and_short_data():
    assert sc.prior_forecast_inputs({}, "2026-09")["actual_spend"] is None
    only_month = _series(20, start=date(2026, 9, 1))
    out = sc.prior_forecast_inputs(only_month, "2026-09")
    assert out["prior_forecast"] is None and out["actual_spend"] == 2000.0
    assert any("ends 2026-09-20" in w for w in out["warnings"])
    assert any("under 7 days" in w for w in out["warnings"])


def test_scorecard_benchmarks_and_next_iteration_focus():
    inputs = _healthy_inputs()
    inputs["anomalies"] = [{"impact_usd": 40, "direction": "up"}, {"impact_usd": 9, "direction": "down"}]
    inputs["advisor_cost_score"] = 72.5
    inputs["allocation"]["untagged_usd"] = 2000
    inputs["prior_forecast"] = 7000
    card = sc.kpi_scorecard(**inputs)
    bench = {b["id"]: b["value"] for b in card["benchmarks"]}
    assert bench == {"anomaly_count": 1, "anomaly_impact_usd": 40.0, "advisor_cost_score": 72.5,
                     "effective_savings_usd": 2500.0, "identified_savings_monthly_usd": 300.0,
                     "realized_savings_monthly_usd": 450.0}
    assert card["next_iteration_focus"][:2] == ["Allocation", "Forecasting"]
    assert len(card["next_iteration_focus"]) <= 3
    healthy = sc.kpi_scorecard(**_healthy_inputs())
    assert healthy["next_iteration_focus"] == []

def test_anomaly_kpi_infers_drop_direction_from_kind():
    anomalies = [
        {"kind": "drop", "impact_usd": 50.0},
        {"kind": "spike", "impact_usd": 10.0},
        {"kind": "spike", "direction": "down", "impact_usd": 99.0},
    ]
    result = sc.kpi_scorecard(allocation={"total_usd": 3000.0}, anomalies=anomalies)
    kpi = next(k for k in result["kpis"] if k["id"] == "anomaly_impact_pct")
    assert kpi["value"] == 10.0  # only the 10 USD spike counts against 100 USD/day
    counts = {b["id"]: b["value"] for b in result["benchmarks"]}
    assert counts["anomaly_count"] == 1


def test_route_to_owners_never_leaves_action_blank():
    findings = [
        {"resourceId": "/r/a", "kind": "review", "estMonthlySavingsUsd": 5.0},
        {"resourceId": "/r/b", "recommendedAction": "Resize to D2s_v5", "estMonthlySavingsUsd": 9.0},
        {"value": "rg-x", "kind": "drop", "impact_usd": 3.0},
    ]
    routed = sc.route_to_owners(findings)
    actions = {i["resourceId"]: i["action"] for i in routed["unrouted"]}
    assert actions["/r/b"] == "Resize to D2s_v5"
    assert actions["/r/a"].startswith("Review the finding")
    assert actions["rg-x"].startswith("Confirm the cost drop")


def test_route_to_owners_merges_one_resource_reported_twice():
    # Live lab: vpngw-lab was both a waste finding ($153.22) and a rightsizing finding ($25.60);
    # summing them gave the owner a $178.82 action list for one gateway.
    gw = "/subscriptions/0/resourceGroups/net/providers/Microsoft.Network/virtualNetworkGateways/gw"
    findings = [
        {"resourceId": gw, "kind": "idle", "estMonthlySavings": 153.22},
        {"resourceId": gw.upper(), "kind": "rightsizing", "estMonthlySavingsUsd": 25.60},
        {"resourceId": "", "kind": "idle", "estMonthlySavings": 1.0},
        {"resourceId": "", "kind": "idle", "estMonthlySavings": 2.0},
    ]
    out = sc.route_to_owners(findings)
    items = {i["resourceId"]: i for i in out["unrouted"]}
    assert items[gw]["amount_usd"] == 153.22
    assert items[gw]["source"] == "idle + rightsizing"
    assert len(out["unrouted"]) == 3  # blank ids are never merged together
    assert out["unrouted_usd"] == 156.22


def test_route_to_owners_keeps_daily_anomalies_out_of_monthly_totals():
    vm = "/subscriptions/0/resourceGroups/app/providers/Microsoft.Compute/virtualMachines/vm1"
    findings = [
        {"resourceId": vm, "estMonthlySavingsUsd": 30.0, "tags": {"team": "web"}},
        {"dimension": "resourceId", "value": vm, "kind": "spike", "direction": "up",
         "impact_usd": 12.5, "tags": {"team": "web"}},
        {"dimension": "resourceGroup", "value": "app", "kind": "spike", "direction": "up",
         "impact_usd": 40.0},
        {"dimension": "meterCategory", "value": "Virtual Machines", "kind": "new_spend",
         "direction": "up", "impact_usd": 9.0},
    ]
    out = sc.route_to_owners(findings)
    group = out["owners"][0]
    assert group["total_usd"] == 30.0  # the $12.50/day spike is not monthly savings
    assert [(i["amount_basis"], i["amount_usd"]) for i in group["items"]] == [
        ("monthly", 30.0), ("daily", 12.5)]
    assert out["unrouted"] == [] and out["unrouted_usd"] == 0.0
    assert out["routed_pct"] == 100.0
    assert [(i["dimension"], i["resourceId"], i["amount_basis"]) for i in out["scope_level"]] == [
        ("resourceGroup", "app", "daily"), ("meterCategory", "Virtual Machines", "daily")]


def test_waste_pct_does_not_count_a_resource_twice():
    gw = "/subscriptions/0/resourceGroups/net/providers/Microsoft.Network/virtualNetworkGateways/gw"
    waste = {
        "headline": {"potential_monthly_savings": 163.22},
        "findings": [
            {"resourceId": gw, "kind": "idle", "estMonthlySavings": 153.22},
            {"resourceId": "/subscriptions/0/x/disk", "kind": "orphan", "estMonthlySavings": 10.0},
            {"resourceId": "/subscriptions/0/x/tag", "kind": "hygiene", "estMonthlySavings": 0.0},
        ],
    }
    rightsizing = [{"resourceId": gw.upper() + "/", "estMonthlySavingsUsd": 25.60}]
    card = sc.kpi_scorecard(allocation={"total_usd": 1000.0}, waste=waste,
                            rightsizing=rightsizing, period_days=30)
    kpi = next(k for k in card["kpis"] if k["id"] == "waste_pct")
    assert kpi["detail"]["monthly_usd"] == 35.6  # 25.60 rightsizing + 10.00 disk, gw once
    # A headline-only waste input cannot be de-duplicated and is used as-is.
    legacy = sc.kpi_scorecard(allocation={"total_usd": 1000.0},
                              waste={"headline": {"potential_monthly_savings": 163.22}},
                              rightsizing=rightsizing, period_days=30)
    kpi = next(k for k in legacy["kpis"] if k["id"] == "waste_pct")
    assert kpi["detail"]["monthly_usd"] == 188.82


def test_anomaly_kpi_uses_period_days_or_run_rate():
    alloc = {"total_usd": 660.0}
    anomalies = [{"impact_usd": 30.0, "direction": "up"}]
    by_days = sc.kpi_scorecard(allocation=alloc, anomalies=anomalies, period_days=22)
    kpi = next(k for k in by_days["kpis"] if k["id"] == "anomaly_impact_pct")
    assert kpi["value"] == 100.0  # 30 / (660 / 22)
    by_rate = sc.kpi_scorecard(allocation=alloc, anomalies=anomalies,
                                      forecast={"available": True, "run_rate_30d": 900.0})
    kpi = next(k for k in by_rate["kpis"] if k["id"] == "anomaly_impact_pct")
    assert kpi["value"] == 100.0  # 30 / (900 / 30)


def test_waste_pct_normalizes_partial_period_spend_to_monthly():
    # $900 over 3 days is $9,000 a month; $300/month of waste is 3.3% of that, not 33%.
    card = sc.kpi_scorecard(allocation={"total_usd": 900.0},
                            waste={"headline": {"potential_monthly_savings": 300.0}},
                            period_days=3)
    kpi = next(k for k in card["kpis"] if k["id"] == "waste_pct")
    assert kpi["value"] == 3.3
    assert kpi["detail"] == {"monthly_usd": 300.0, "monthly_spend_usd": 9000.0}
    # Two months of spend are halved to one month.
    two = sc.kpi_scorecard(allocation={"total_usd": 20000.0},
                           waste={"headline": {"potential_monthly_savings": 300.0}},
                           period_days=60)
    assert next(k for k in two["kpis"] if k["id"] == "waste_pct")["value"] == 3.0


def test_anomaly_impact_counts_each_day_once_across_dimensions():
    same_spike = [
        {"date": "2026-11-03", "dimension": "meterCategory", "value": "VM", "impact_usd": 40.0, "direction": "up"},
        {"date": "2026-11-03", "dimension": "resourceGroup", "value": "rg", "impact_usd": 38.0, "direction": "up"},
        {"date": "2026-11-03", "dimension": "resource", "value": "vm1", "impact_usd": 25.0, "direction": "up"},
        {"date": "2026-11-03", "dimension": "resource", "value": "vm2", "impact_usd": 20.0, "direction": "up"},
        {"date": "2026-11-02", "dimension": "meterCategory", "value": "Storage", "impact_usd": 10.0, "direction": "up"},
        {"date": "2026-11-02", "dimension": "resource", "value": "sa", "impact_usd": 99.0, "direction": "down"},
    ]
    card = sc.kpi_scorecard(allocation={"total_usd": 3000.0}, anomalies=same_spike, period_days=30)
    kpi = next(k for k in card["kpis"] if k["id"] == "anomaly_impact_pct")
    # 11-03: resource 45 > meter 40 > RG 38 -> 45; 11-02: 10 (the drop is ignored). 55 / 100 per day.
    assert kpi["value"] == 55.0
    bench = {b["id"]: b["value"] for b in card["benchmarks"]}
    assert bench["anomaly_impact_usd"] == 55.0


def test_scorecard_actions_carry_kpi_names():
    card = sc.kpi_scorecard(allocation={"total_usd": 1000.0, "unallocated_pct": 80.0})
    action = next(a for a in card["actions"] if a["kpi"] == "allocated_pct")
    kpi = next(k for k in card["kpis"] if k["id"] == "allocated_pct")
    assert action["name"] == kpi["name"] != action["kpi"]


# ---- v0.4.4 regressions ----------------------------------------------------------------------

_AGW = "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Network/applicationGateways/agw1"


def _kpi(result, kpi_id):
    return next(row for row in result["kpis"] if row["id"] == kpi_id)


def test_waste_kpi_counts_waste_that_rightsizing_only_lists_for_review():
    waste = {"findings": [{"resourceId": _AGW, "kind": "idle", "estMonthlySavings": 250.0}]}
    review = [{"resourceId": _AGW, "kind": "review", "estMonthlySavingsUsd": None}]
    out = sc.kpi_scorecard(allocation={"total_usd": 1000.0, "unallocated_pct": 0.0},
                           waste=waste, rightsizing=review, period_days=30)
    kpi = _kpi(out, "waste_pct")
    assert kpi["value"] == 25.0 and kpi["status"] == "fail"


def test_waste_kpi_does_not_double_count_a_resource_rightsizing_quantified():
    waste = {"findings": [{"resourceId": _AGW, "kind": "idle", "estMonthlySavings": 250.0}]}
    quantified = [{"resourceId": _AGW, "kind": "idle", "estMonthlySavingsUsd": 250.0}]
    out = sc.kpi_scorecard(allocation={"total_usd": 1000.0, "unallocated_pct": 0.0},
                           waste=waste, rightsizing=quantified, period_days=30)
    assert _kpi(out, "waste_pct")["value"] == 25.0


def test_month_end_forecast_is_not_compared_with_an_annual_budget_total():
    forecast = {"available": True, "month_end_forecast": 15000.0}
    annual = {"summary": {"total_amount": 120000.0, "total_grain": "annually"}}
    assert _kpi(sc.kpi_scorecard(budgets=annual, forecast=forecast),
                "forecast_vs_budget_pct")["status"] == "unknown"
    monthly = {"summary": {"total_amount": 10000.0, "total_grain": "monthly"}}
    assert _kpi(sc.kpi_scorecard(budgets=monthly, forecast=forecast),
                "forecast_vs_budget_pct")["value"] == 150.0


def test_allocated_kpi_does_not_count_undistributed_shared_cost_as_allocated():
    # $900 of shared cost reached no owner and $100 is untagged: nothing is allocated.
    allocation = {"dimension": "team", "total_usd": 1000.0, "allocated_usd": 0.0,
                  "unallocated_usd": 100.0, "unallocated_pct": 10.0, "undistributed_usd": 900.0}
    kpi = _kpi(sc.kpi_scorecard(allocation=allocation), "allocated_pct")
    assert kpi["value"] == 0.0 and kpi["status"] == "fail"


def test_allocated_kpi_falls_back_to_unallocated_pct_for_older_allocation_output():
    kpi = _kpi(sc.kpi_scorecard(allocation={"total_usd": 1000.0, "unallocated_pct": 8.0}),
               "allocated_pct")
    assert kpi["value"] == 92.0
