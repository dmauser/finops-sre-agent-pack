"""Layer-1 unit tests for the budget-governance skill (offline, deterministic)."""

import importlib.util
from datetime import date
from pathlib import Path

_PATH = (
    Path(__file__).resolve().parent.parent
    / "plugins"
    / "finops"
    / "skills"
    / "finops-budget-governance"
    / "budget.py"
)
_spec = importlib.util.spec_from_file_location("budget", _PATH)
budget = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(budget)

evaluate_budgets = budget.evaluate_budgets

# Anchor every date-sensitive test so run-rate math is deterministic (day 15 of 31-day July).
AS_OF = date(2026, 7, 15)


def _budget(name, amount, current, *, forecast=None, notifications=None,
            time_grain="Monthly", scope_id=None):
    props = {
        "amount": amount,
        "category": "Cost",
        "timeGrain": time_grain,
        "currentSpend": {"amount": current, "unit": "USD"},
    }
    if forecast is not None:
        props["forecastSpend"] = {"amount": forecast, "unit": "USD"}
    if notifications is not None:
        props["notifications"] = notifications
    return {
        "name": name,
        "id": (scope_id or f"/subscriptions/s/providers/Microsoft.Consumption/budgets/{name}"),
        "properties": props,
    }


def _sub_budget(subscription, name):
    return f"/subscriptions/{subscription}/providers/Microsoft.Consumption/budgets/{name}"


def test_empty_budgets_is_a_first_class_finding():
    out = evaluate_budgets([], as_of=AS_OF)
    assert out["no_budgets"] is True
    assert out["budget_count"] == 0
    assert out["budgets"] == []
    assert out["gates"] == []


def test_none_input_is_treated_as_empty():
    out = evaluate_budgets(as_of=AS_OF)
    assert out["no_budgets"] is True


def test_over_budget_status_and_gate():
    b = _budget("m", 1000.0, 1100.0)
    out = evaluate_budgets([b], as_of=AS_OF)
    e = out["budgets"][0]
    assert e["status"] == "over_budget"
    assert e["pct_used"] == 110.0
    assert out["summary"]["over_budget"] == 1
    assert out["gates"][0]["name"] == "m"
    assert "1100.0 USD spent vs 1000.0" in out["gates"][0]["reason"]


def test_native_forecast_preferred_over_run_rate():
    # currentSpend 400 at day 15/30 would run-rate to ~800, but Azure says 1300 -> forecast_over.
    b = _budget("m", 1000.0, 400.0, forecast=1300.0)
    e = evaluate_budgets([b], as_of=AS_OF)["budgets"][0]
    assert e["forecast_source"] == "azure"
    assert e["forecast_spend"] == 1300.0
    assert e["status"] == "forecast_over"
    assert e["pct_forecast"] == 130.0


def test_run_rate_fallback_when_forecast_absent():
    # No forecastSpend: July 15 has 14 complete days of 31, 600 spent -> 600 / (14/31) = 1328.57.
    b = _budget("m", 1000.0, 600.0)
    e = evaluate_budgets([b], as_of=AS_OF)["budgets"][0]
    assert e["forecast_source"] == "run-rate"
    assert e["forecast_spend"] == 1328.57
    assert e["status"] == "forecast_over"


def _with_period(b, start, end="2030-01-01T00:00:00Z"):
    b["properties"]["timePeriod"] = {"startDate": start, "endDate": end}
    return b


def test_run_rate_uses_real_february_length():
    b = _with_period(_budget("m", 1000.0, 140.0), "2026-01-01T00:00:00Z")
    e = evaluate_budgets([b], as_of=date(2026, 2, 14))["budgets"][0]
    assert e["forecast_spend"] == 301.54  # 13 complete days of 28


def test_quarterly_recurring_budget_gets_run_rate_forecast():
    # Calendar Q3 2026 = Jul 1..Sep 30 (92 days); Aug 15 has 45 complete days.
    b = _with_period(_budget("q", 3000.0, 1600.0, time_grain="Quarterly"),
                     "2026-01-01T00:00:00Z")
    e = evaluate_budgets([b], as_of=date(2026, 8, 15))["budgets"][0]
    assert e["forecast_source"] == "run-rate"
    assert e["forecast_spend"] == 3271.11
    assert e["status"] == "forecast_over"


def test_quarterly_window_anchored_at_start_month():
    # Starts in Feb -> windows Feb-Apr, May-Jul, Aug-Oct. Aug 1 is day 1 of 92.
    b = _with_period(_budget("q", 3000.0, 10.0, time_grain="Quarterly"),
                     "2026-02-01T00:00:00Z")
    e = evaluate_budgets([b], as_of=date(2026, 8, 1))["budgets"][0]
    assert e["forecast_spend"] == 920.0


def test_annual_recurring_budget_gets_run_rate_forecast():
    b = _with_period(_budget("y", 12000.0, 3650.0, time_grain="Annually"),
                     "2025-01-01T00:00:00Z")
    e = evaluate_budgets([b], as_of=date(2026, 4, 10))["budgets"][0]  # 99 complete days of 365
    assert e["forecast_source"] == "run-rate"
    assert e["forecast_spend"] == 13457.07


def test_budget_not_started_has_no_run_rate():
    b = _with_period(_budget("m", 1000.0, 0.0), "2026-09-01T00:00:00Z")
    e = evaluate_budgets([b], as_of=AS_OF)["budgets"][0]
    assert e["forecast_source"] == "unavailable"


def test_summary_totals_single_currency():
    out = evaluate_budgets([_budget("a", 100.0, 10.0, forecast=20.0, scope_id=_sub_budget("s1", "a")),
                            _budget("b", 200.0, 30.0, forecast=40.0, scope_id=_sub_budget("s2", "b"))],
                           as_of=AS_OF)
    s = out["summary"]
    assert s["currency"] == "USD"
    assert (s["total_amount"], s["total_current"], s["total_forecast"]) == (300.0, 40.0, 60.0)


def test_summary_never_sums_across_currencies():
    eur = _budget("eur", 500.0, 50.0, forecast=100.0, scope_id=_sub_budget("s2", "eur"))
    eur["properties"]["currentSpend"]["unit"] = "EUR"
    out = evaluate_budgets([_budget("usd", 100.0, 10.0, forecast=20.0), eur], as_of=AS_OF)
    s = out["summary"]
    assert s["currency"] is None
    assert s["total_amount"] is None and s["total_current"] is None
    assert s["totals_by_currency"]["EUR"]["total_amount"] == 500.0
    assert s["totals_by_currency"]["USD"]["total_current"] == 10.0


def test_at_risk_band_by_actual_pct():
    # 85% spent, run-rate forecast still under budget on an already-late window -> at_risk.
    b = _budget("m", 1000.0, 850.0, forecast=950.0)
    e = evaluate_budgets([b], as_of=AS_OF)["budgets"][0]
    assert e["status"] == "at_risk"
    assert out_gate_names(evaluate_budgets([b], as_of=AS_OF)) == []  # at_risk does not gate


def test_on_track_low_spend():
    b = _budget("m", 1000.0, 100.0, forecast=300.0)
    e = evaluate_budgets([b], as_of=AS_OF)["budgets"][0]
    assert e["status"] == "on_track"


def test_budget_own_notification_thresholds_evaluated():
    notifications = {
        "actual_80": {"enabled": True, "threshold": 80, "thresholdType": "Actual"},
        "fcst_100": {"enabled": True, "threshold": 100, "thresholdType": "Forecasted"},
        "actual_50": {"enabled": True, "threshold": 50, "thresholdType": "Actual"},
    }
    b = _budget("m", 1000.0, 850.0, forecast=1200.0, notifications=notifications)
    e = evaluate_budgets([b], as_of=AS_OF)["budgets"][0]
    names = [n["name"] for n in e["breached_notifications"]]
    # 85% actual breaches actual_80 and actual_50; 120% forecast breaches fcst_100.
    assert set(names) == {"actual_80", "fcst_100", "actual_50"}
    # sorted by threshold descending
    assert e["breached_notifications"][0]["threshold"] == 100


def test_disabled_notification_ignored():
    notifications = {"off": {"enabled": False, "threshold": 10, "thresholdType": "Actual"}}
    b = _budget("m", 1000.0, 900.0, forecast=950.0, notifications=notifications)
    e = evaluate_budgets([b], as_of=AS_OF)["budgets"][0]
    assert e["breached_notifications"] == []


def test_mtd_crosscheck_flags_discrepancy():
    b = _budget("m", 1000.0, 500.0, forecast=900.0)
    out = evaluate_budgets([b], as_of=AS_OF, mtd_spend={"m": 650.0})
    cc = out["budgets"][0]["mtd_crosscheck"]
    assert cc["azure_current"] == 500.0
    assert cc["agent_mtd"] == 650.0
    assert cc["delta"] == 150.0
    assert cc["delta_pct"] == 30.0


def test_mtd_crosscheck_absent_when_not_provided():
    b = _budget("m", 1000.0, 500.0, forecast=900.0)
    e = evaluate_budgets([b], as_of=AS_OF)["budgets"][0]
    assert e["mtd_crosscheck"] is None


def test_budgets_sorted_by_severity():
    ok = _budget("ok", 1000.0, 100.0, forecast=200.0)
    over = _budget("over", 1000.0, 1200.0)
    fcst = _budget("fcst", 1000.0, 400.0, forecast=1100.0)
    out = evaluate_budgets([ok, fcst, over], as_of=AS_OF)
    assert [e["name"] for e in out["budgets"]] == ["over", "fcst", "ok"]
    assert len(out["gates"]) == 2


def test_non_numeric_amount_does_not_crash():
    b = _budget("m", None, 500.0)
    e = evaluate_budgets([b], as_of=AS_OF)["budgets"][0]
    assert e["amount"] is None
    assert e["pct_used"] is None
    assert e["status"] == "unknown"  # never "on_track": nothing is known about it


def test_resource_group_scope_extracted():
    scope_id = ("/subscriptions/s/resourceGroups/rg1/providers/"
                "Microsoft.Consumption/budgets/m")
    b = _budget("m", 1000.0, 100.0, forecast=200.0, scope_id=scope_id)
    e = evaluate_budgets([b], as_of=AS_OF)["budgets"][0]
    assert e["scope"] == "/subscriptions/s/resourceGroups/rg1"


def out_gate_names(out):
    return [g["name"] for g in out["gates"]]

def test_evaluate_budgets_accepts_full_list_response():
    one = {"name": "sub-budget", "id": "/subscriptions/s/providers/Microsoft.Consumption/budgets/sub-budget",
           "properties": {"amount": 100, "timeGrain": "Monthly", "currentSpend": {"amount": 20, "unit": "USD"}}}
    from_list = evaluate_budgets([one], as_of=AS_OF)
    from_response = evaluate_budgets({"value": [one]}, as_of=AS_OF)
    assert from_response == from_list
    assert from_response["budget_count"] == 1
    assert evaluate_budgets(one, as_of=AS_OF)["budget_count"] == 1
    assert evaluate_budgets({"value": []}, as_of=AS_OF)["no_budgets"] is True


def test_nested_budgets_are_not_double_counted_in_portfolio_totals():
    # Live lab: three resource-group budgets sit inside the subscription budget; summing all four
    # reported a $2,330 "portfolio" for one subscription.
    sub = "/subscriptions/s"
    parent = _budget("sub-budget", 2000.0, 400.0, forecast=900.0,
                     scope_id=f"{sub}/providers/Microsoft.Consumption/budgets/sub-budget")
    child = _budget("rg-budget", 300.0, 350.0, forecast=500.0,
                    scope_id=f"{sub}/resourceGroups/RG-A/providers/Microsoft.Consumption/budgets/rg-budget")
    sibling = _budget("other-sub", 100.0, 10.0, forecast=20.0,
                      scope_id="/subscriptions/s2/providers/Microsoft.Consumption/budgets/other-sub")
    out = evaluate_budgets([parent, child, sibling], as_of=AS_OF)
    summary = out["summary"]
    assert summary["total_amount"] == 2100.0
    assert summary["total_current"] == 410.0
    assert summary["total_forecast"] == 920.0
    assert summary["nested_excluded"] == 1
    nested = {e["name"]: e["nested_in"] for e in out["budgets"]}
    assert nested == {"sub-budget": None, "rg-budget": "sub-budget", "other-sub": None}
    # The nested budget is still evaluated and gated on its own.
    assert [g["name"] for g in out["gates"]] == ["rg-budget"]
    # /subscriptions/s is not a parent of /subscriptions/s2 (ARM prefix boundary).
    assert nested["other-sub"] is None


def test_filtered_parent_budget_does_not_hide_a_child():
    sub = "/subscriptions/s"
    parent = _budget("filtered", 2000.0, 400.0, forecast=900.0,
                     scope_id=f"{sub}/providers/Microsoft.Consumption/budgets/filtered")
    parent["properties"]["filter"] = {"dimensions": {"name": "ResourceGroupName",
                                                     "operator": "In", "values": ["rg-b"]}}
    child = _budget("rg-budget", 300.0, 100.0, forecast=200.0,
                    scope_id=f"{sub}/resourceGroups/rg-a/providers/Microsoft.Consumption/budgets/rg-budget")
    out = evaluate_budgets([parent, child], as_of=AS_OF)
    assert out["summary"]["total_amount"] == 2300.0
    assert out["summary"]["nested_excluded"] == 0


# ---- v0.4.4 regressions: wrong statuses and double-counted totals ----------------------------


def test_run_rate_does_not_count_the_partial_current_day():
    # July 2 with one complete day of spend (40): the month lands at 40 * 31 = 1240, over a
    # 1000 budget. Counting July 2 as a full day halved it to 620 and reported "on_track".
    e = evaluate_budgets([_budget("m", 1000.0, 40.0)], as_of=date(2026, 7, 2))["budgets"][0]
    assert e["forecast_spend"] == 1240.0
    assert e["status"] == "forecast_over"


def test_budget_without_an_amount_is_unknown_not_on_track():
    out = evaluate_budgets([_budget("m", None, 99999.0)], as_of=AS_OF)
    assert out["budgets"][0]["status"] == "unknown"
    assert out["summary"]["unknown"] == 1 and out["summary"]["on_track"] == 0
    # Its spend is not added against a zero budget.
    assert out["budgets"][0]["in_totals"] is False
    assert out["summary"]["total_current"] is None


def test_numeric_strings_are_read_as_amounts():
    b = _budget("m", "1000", 0.0)
    b["properties"]["currentSpend"] = {"amount": "1500.0", "unit": "USD"}
    e = evaluate_budgets([b], as_of=AS_OF)["budgets"][0]
    assert (e["amount"], e["current_spend"], e["status"]) == (1000.0, 1500.0, "over_budget")


def test_filtered_budget_on_the_same_scope_is_not_added_to_the_totals():
    whole = _budget("sub", 1000.0, 600.0, forecast=900.0, scope_id=_sub_budget("s1", "sub"))
    team = _budget("team-a", 400.0, 300.0, forecast=380.0, scope_id=_sub_budget("s1", "team-a"))
    team["properties"]["filter"] = {"tags": {"name": "team", "operator": "In", "values": ["a"]}}
    out = evaluate_budgets([team, whole], as_of=AS_OF)
    s = out["summary"]
    assert (s["total_amount"], s["total_current"], s["total_forecast"]) == (1000.0, 600.0, 900.0)
    assert {e["name"]: e["nested_in"] for e in out["budgets"]} == {"sub": None, "team-a": "sub"}


def test_duplicate_budgets_on_one_scope_count_once_whatever_the_order():
    small = _budget("soft", 800.0, 600.0, forecast=900.0, scope_id=_sub_budget("s1", "soft"))
    large = _budget("hard", 1000.0, 600.0, forecast=900.0, scope_id=_sub_budget("s1", "hard"))
    for order in ([small, large], [large, small]):
        out = evaluate_budgets(order, as_of=AS_OF)
        assert out["summary"]["total_amount"] == 1000.0
        assert out["summary"]["total_current"] == 600.0
        assert {e["name"]: e["nested_in"] for e in out["budgets"]} == {"hard": None, "soft": "hard"}


def test_monthly_and_annual_budgets_are_never_added_together():
    monthly = _budget("monthly", 1000.0, 600.0, forecast=900.0, scope_id=_sub_budget("s1", "monthly"))
    annual = _budget("annual", 12000.0, 6600.0, forecast=11500.0, time_grain="Annually",
                     scope_id=_sub_budget("s1", "annual"))
    out = evaluate_budgets([annual, monthly], as_of=AS_OF)
    s = out["summary"]
    assert s["total_grain"] == "monthly" and s["other_grain_excluded"] == 1
    assert (s["total_amount"], s["total_current"]) == (1000.0, 600.0)
    assert {e["name"]: e["in_totals"] for e in out["budgets"]} == {"monthly": True, "annual": False}
    # The annual budget is still evaluated on its own.
    assert len(out["budgets"]) == 2


def test_annual_only_portfolio_reports_its_grain():
    annual = _budget("annual", 12000.0, 6600.0, forecast=11500.0, time_grain="Annually")
    s = evaluate_budgets([annual], as_of=AS_OF)["summary"]
    assert (s["total_grain"], s["total_amount"], s["other_grain_excluded"]) == ("annually", 12000.0, 0)


_MG = "/providers/Microsoft.Management/managementGroups/Corp"


def _mg_and_subscription_budgets():
    group = _budget("mg", 5000.0, 3000.0, forecast=4500.0,
                    scope_id=f"{_MG}/providers/Microsoft.Consumption/budgets/mg")
    child = _budget("sub", 1000.0, 600.0, forecast=900.0, scope_id=_sub_budget("S1", "sub"))
    return [group, child]


def test_subscription_budget_inside_a_management_group_budget_is_nested_when_membership_is_known():
    out = evaluate_budgets(_mg_and_subscription_budgets(), as_of=AS_OF,
                           management_group_subscriptions={"corp": ["/subscriptions/s1"]})
    s = out["summary"]
    assert (s["total_amount"], s["total_current"], s["nested_excluded"]) == (5000.0, 3000.0, 1)
    assert s["warnings"] == []


def test_management_group_budget_without_membership_warns_about_double_counting():
    s = evaluate_budgets(_mg_and_subscription_budgets(), as_of=AS_OF)["summary"]
    assert s["nested_excluded"] == 0
    assert len(s["warnings"]) == 1 and "management_group_subscriptions" in s["warnings"][0]
