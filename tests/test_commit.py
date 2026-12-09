"""Layer-1 unit tests for the commitment advisor (offline, deterministic, no Azure)."""

import importlib.util
from datetime import date
from pathlib import Path

_PATH = (
    Path(__file__).resolve().parent.parent
    / "plugins" / "finops" / "skills" / "finops-commitment-advisor" / "commit.py"
)
_spec = importlib.util.spec_from_file_location("commit", _PATH)
commit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(commit)

analyze = commit.analyze_commitments

SUB = "/subscriptions/11111111-1111-1111-1111-111111111111"
OTHER = "/subscriptions/22222222-2222-2222-2222-222222222222"
TODAY = date(2025, 6, 1)


def _reservation(name, *, scope_type="Single", scopes=(SUB,), util30=95.0, util7=None,
                 expiry="2026-06-01T00:00:00Z", renew=True, state="Succeeded"):
    aggregates = []
    if util7 is not None:
        aggregates.append({"grain": 7, "grainUnit": "days", "value": util7})
    if util30 is not None:
        aggregates.append({"grain": 30, "grainUnit": "days", "value": util30})
    return {
        "id": f"/providers/microsoft.capacity/reservationOrders/o/reservations/{name}",
        "sku": {"name": "Standard_D2s_v5"},
        "properties": {
            "displayName": name, "reservedResourceType": "VirtualMachines", "term": "P1Y",
            "quantity": 2, "appliedScopeType": scope_type, "appliedScopes": list(scopes),
            "renew": renew, "expiryDateTime": expiry, "displayProvisioningState": state,
            "utilization": {"aggregates": aggregates},
        },
    }


def _ri_rec(term, net, *, sku="Standard_E4s_v5", on_demand=None, currency=None):
    savings = {"currency": currency, "value": net} if currency else net
    return {
        "location": "eastus",
        "properties": {
            "subscriptionId": SUB.split("/")[-1], "resourceType": "virtualmachines",
            "skuName": sku, "scope": "Single", "lookBackPeriod": "Last30Days", "term": term,
            "recommendedQuantity": 1, "netSavings": savings,
            "costWithNoReservedInstances": on_demand,
        },
    }


def _sp_rec(term, savings, hours=720, currency="USD"):
    return {
        "kind": "SavingsPlan",
        "properties": {
            "subscriptionId": SUB.split("/")[-1], "scope": "Single", "term": term,
            "lookBackPeriod": "Last30Days", "totalHours": hours, "currencyCode": currency,
            "recommendationDetails": {"savingsAmount": savings, "commitmentAmount": 2.0},
        },
    }


def test_reservation_net_savings_is_normalized_by_term_months():
    result = analyze(reservation_recommendations=[_ri_rec("P1Y", 1200.0), _ri_rec("P3Y", 7200.0)],
                     currency="USD", as_of=TODAY)
    [rec] = result["purchases"]
    assert rec["term"] == "P3Y"
    assert rec["est_monthly_savings"] == 200.0
    assert rec["alternatives"] == [{"term": "P1Y", "est_monthly_savings": 100.0}]
    assert result["headline"]["potential_monthly_savings"] == 200.0


def test_savings_plan_savings_is_normalized_by_lookback_hours():
    result = analyze(benefit_recommendations=[_sp_rec("P3Y", 300.0, hours=720)], as_of=TODAY)
    [rec] = result["purchases"]
    assert rec["est_monthly_savings"] == round(300.0 / 720 * 730, 2)
    assert rec["currency"] == "USD"


def test_savings_plan_falls_back_to_lookback_period_when_hours_missing():
    item = _sp_rec("P1Y", 70.0, hours=None)
    item["properties"]["lookBackPeriod"] = "Last7Days"
    [rec] = analyze(benefit_recommendations=[item], as_of=TODAY)["purchases"]
    assert rec["est_monthly_savings"] == round(70.0 / 168 * 730, 2)


def test_reservation_and_savings_plan_are_alternatives_not_summed():
    result = analyze(reservation_recommendations=[_ri_rec("P3Y", 3600.0)],
                     benefit_recommendations=[_sp_rec("P3Y", 50.0)],
                     currency="USD", as_of=TODAY)
    assert result["headline"]["potential_monthly_savings"] == 100.0
    assert result["headline"]["best_family"] == "reservation"
    assert any("alternatives" in w for w in result["warnings"])


def test_modern_amount_objects_carry_currency():
    result = analyze(reservation_recommendations=[_ri_rec("P1Y", 1200.0, currency="eur")],
                     as_of=TODAY)
    assert result["purchases"][0]["currency"] == "EUR"
    assert result["currency"] == "EUR"


def test_mixed_currencies_have_no_single_headline():
    result = analyze(reservation_recommendations=[_ri_rec("P1Y", 1200.0, currency="EUR")],
                     benefit_recommendations=[_sp_rec("P1Y", 100.0, currency="USD")],
                     as_of=TODAY)
    assert result["headline"]["potential_monthly_savings"] is None
    assert set(result["totals_by_currency"]) == {"EUR", "USD"}


def test_small_and_malformed_recommendations_are_dropped():
    bad = _ri_rec("P9Y", 1000.0)
    result = analyze(reservation_recommendations=[_ri_rec("P1Y", 12.0), bad],
                     currency="USD", as_of=TODAY)
    assert result["purchases"] == []
    assert any("skipped" in w for w in result["warnings"])


def test_underutilized_uses_30_day_then_7_day():
    result = analyze(reservations=[
        _reservation("low30", util30=50.0, util7=99.0),
        _reservation("low7", util30=None, util7=40.0),
        _reservation("fine", util30=97.0),
    ], as_of=TODAY)
    assert [c["name"] for c in result["underutilized"]] == ["low7", "low30"]
    assert result["underutilized"][1]["utilization"] == 50.0


def test_expiring_only_without_auto_renew_inside_window():
    result = analyze(reservations=[
        _reservation("soon", expiry="2025-06-20T00:00:00Z", renew=False),
        _reservation("renews", expiry="2025-06-20T00:00:00Z", renew=True),
        _reservation("later", expiry="2025-12-01T00:00:00Z", renew=False),
    ], as_of=TODAY)
    assert [c["name"] for c in result["expiring"]] == ["soon"]
    assert result["expiring"][0]["days_to_expiry"] == 19


def test_single_scope_outside_boundary_is_excluded_shared_is_kept():
    result = analyze(reservations=[
        _reservation("mine"),
        _reservation("theirs", scopes=(OTHER,)),
        _reservation("shared", scope_type="Shared", scopes=()),
    ], managed_scopes=[SUB], as_of=TODAY)
    names = [c["name"] for c in result["inventory"]]
    assert names == ["mine", "shared"]
    assert any("excluded" in w for w in result["warnings"])
    assert any("Shared" in w for w in result["warnings"])


def test_cancelled_commitments_are_not_inventoried():
    result = analyze(reservations=[_reservation("gone", state="Cancelled")], as_of=TODAY)
    assert result["inventory"] == []


def test_savings_plan_inventory_reads_hourly_commitment_and_scope_properties():
    plan = {
        "id": "/providers/Microsoft.BillingBenefits/savingsPlanOrders/o/savingsPlans/sp1",
        "sku": {"name": "Compute_Savings_Plan"},
        "properties": {
            "displayName": "sp1", "term": "P3Y", "appliedScopeType": "Single",
            "appliedScopeProperties": {"subscriptionId": SUB},
            "commitment": {"grain": "Hourly", "currencyCode": "usd", "amount": 4.5},
            "renew": False, "expiryDateTime": "2028-01-01T00:00:00Z",
            "displayProvisioningState": "Succeeded",
            "utilization": {"aggregates": [{"grain": 30, "value": 72.0}]},
        },
    }
    result = analyze(savings_plans=[plan], managed_scopes=[SUB], as_of=TODAY)
    [sp] = result["inventory"]
    assert sp["kind"] == "savings_plan"
    assert sp["hourly_commitment"] == 4.5
    assert sp["commitment_currency"] == "USD"
    assert result["underutilized"][0]["name"] == "sp1"


def test_coverage_from_amortized_rows():
    rows = [
        {"cost": 60.0, "chargeType": "Usage", "pricingModel": "Reservation",
         "meterCategory": "Virtual Machines"},
        {"cost": 40.0, "chargeType": "Usage", "pricingModel": "OnDemand",
         "meterCategory": "Virtual Machines"},
        {"cost": 100.0, "chargeType": "Usage", "pricingModel": "OnDemand",
         "meterCategory": "Storage"},
        {"cost": 15.0, "chargeType": "UnusedReservation", "pricingModel": "Reservation"},
        {"cost": 5.0, "chargeType": "Usage", "pricingModel": "Spot",
         "meterCategory": "Virtual Machines"},
    ]
    coverage = analyze(usage_rows=rows, as_of=TODAY)["coverage"]
    # Storage is usage no commitment covers here: it is reported, but not in the denominator.
    assert coverage["coverage_pct"] == 60.0
    assert coverage["on_demand_cost"] == 40.0
    assert coverage["other_on_demand_cost"] == 100.0
    assert coverage["coverage_pct_all_usage"] == 30.0
    assert [c["meter_category"] for c in coverage["by_meter_category"]] == ["Virtual Machines"]
    assert coverage["unused_commitment_cost"] == 15.0
    vm = next(c for c in coverage["by_meter_category"] if c["meter_category"] == "Virtual Machines")
    assert vm["coverage_pct"] == 60.0


def test_hybrid_benefit_candidates():
    win = f"{SUB}/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/win"
    ahb = f"{SUB}/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/ahb"
    lin = f"{SUB}/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/lin"
    sql = f"{SUB}/resourceGroups/rg/providers/Microsoft.SqlVirtualMachine/sqlVirtualMachines/sql"
    dev = f"{SUB}/resourceGroups/rg/providers/Microsoft.SqlVirtualMachine/sqlVirtualMachines/dev"
    outside = f"{OTHER}/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/win2"

    def vm(rid, os_type, license_type=None):
        return {"id": rid, "properties": {"licenseType": license_type,
                                          "storageProfile": {"osDisk": {"osType": os_type}}}}

    result = analyze(
        vms=[vm(win, "Windows"), vm(ahb, "Windows", "Windows_Server"), vm(lin, "Linux"),
             vm(outside, "Windows")],
        sql_vms=[{"id": sql, "properties": {"sqlServerLicenseType": "PAYG",
                                            "sqlImageSku": "Enterprise"}},
                 {"id": dev, "properties": {"sqlServerLicenseType": "PAYG",
                                            "sqlImageSku": "Developer"}}],
        costs={sql.upper(): 900.0, win: 300.0},
        managed_scopes=[SUB], as_of=TODAY,
    )
    ids = [c["resourceId"] for c in result["hybrid_benefit"]]
    assert ids == [sql, win]
    assert result["hybrid_benefit"][0]["monthly_cost"] == 900.0
    assert any("entitlement" in w for w in result["warnings"])


def test_empty_input_is_stable():
    result = analyze(as_of=TODAY)
    assert result["headline"]["commitment_count"] == 0
    assert result["headline"]["potential_monthly_savings"] is None
    assert result["coverage"] is None
    assert result["warnings"] == []
    assert result["headline"]["inventory_unavailable"] == []


def test_inventory_unavailable_is_a_gap_not_zero_commitments():
    rows = [
        {"cost": 60.0, "chargeType": "Usage", "pricingModel": "SavingsPlan",
         "meterCategory": "Virtual Machines"},
        {"cost": 40.0, "chargeType": "Usage", "pricingModel": "OnDemand",
         "meterCategory": "Virtual Machines"},
        {"cost": 8.0, "chargeType": "UnusedSavingsPlan", "pricingModel": "SavingsPlan"},
    ]
    result = analyze(usage_rows=rows, as_of=TODAY,
                     inventory_unavailable=["savings_plan", "reservation", "bogus"])
    assert result["headline"]["inventory_unavailable"] == ["reservation", "savings_plan"]
    gap = next(w for w in result["warnings"] if w.startswith("Commitment inventory unavailable"))
    assert "Reservations Reader" in gap and "Savings plan Reader" in gap
    assert result["headline"]["coverage_pct"] == 60.0
    assert result["headline"]["unused_commitment_cost"] == 8.0


def test_shared_scope_benefit_recommendations_are_excluded_for_managed_scope():
    shared = {
        "kind": "SavingsPlan",
        "properties": {
            "scope": "Shared",
            "term": "P3Y",
            "lookBackPeriod": "Last30Days",
            "costWithoutBenefit": 2_000_000.0,
            "recommendationDetails": {"savingsAmount": 500_000.0, "commitmentAmount": 1000.0},
            "totalHours": 720,
        },
    }
    out = analyze(
        benefit_recommendations=[shared],
        managed_scopes=[SUB],
        as_of=TODAY,
    )
    assert out["purchases"] == []
    assert any("Shared-scope" in w for w in out["warnings"])


ACCOUNT = "/providers/Microsoft.Billing/billingAccounts/1234:5678"


def _lot(name, *, original=120000.0, closed=None, used=None, status="Active",
         start="2025-01-01T00:00:00Z", end="2025-12-31T00:00:00Z", source="ConsumptionCommitment",
         **extra):
    props = {"source": source, "status": status, "startDate": start, "expirationDate": end,
             "purchasedDate": "2024-12-15T00:00:00Z", **extra}
    if original is not None:
        props["originalAmount"] = {"currency": "USD", "value": original}
    if closed is not None:
        props["closedBalance"] = {"currency": "USD", "value": closed}
    if used is not None:
        props["usedAmount"] = {"currency": "USD", "value": used}
    return {"id": f"{ACCOUNT}/providers/Microsoft.Consumption/lots/{name}", "name": name,
            "type": "Microsoft.Consumption/lots", "properties": props}


def _invoices(name, amount, months=(2, 3, 4, 5, 6)):
    return [{"properties": {
        "lotId": f"{ACCOUNT}/providers/Microsoft.Consumption/lots/{name}",
        "lotSource": "ConsumptionCommitment", "eventType": "SettledCharges",
        "transactionDate": f"2025-{m:02d}-05T00:09:13Z",
        "charges": {"currency": "USD", "value": -amount}}} for m in months]


MACC_TODAY = date(2025, 6, 15)


def test_macc_trailing_burn_forecasts_on_track_and_overage():
    lots = [_lot("G1", closed=60000.0)]
    result = analyze(as_of=MACC_TODAY, macc_lots=lots, macc_events=_invoices("G1", 12000.0))
    lot = result["macc"]["lots"][0]
    months_left = (date(2025, 12, 31) - date(2025, 6, 5)).days / commit.DAYS_PER_MONTH
    assert lot["balance_as_of"] == "2025-06-05"
    assert lot["consumed_to_date"] == 60000.0 and lot["consumed_pct"] == 50.0
    assert lot["forecast_basis"] == "trailing_3_invoice_months"
    assert lot["run_rate_monthly"] == 12000.0
    assert lot["required_monthly_burn"] == round(60000.0 / months_left, 2)
    assert lot["projected_overage"] == round(12000.0 * months_left - 60000.0, 2)
    assert lot["projected_shortfall"] == 0.0
    assert lot["status"] == "on_track"
    assert result["headline"]["macc_status"] == "on_track"
    assert result["macc"]["summary"]["remaining_balance"] == 60000.0


def test_macc_pace_just_below_required_is_at_risk_far_below_is_shortfall():
    at_risk = commit.analyze_macc([_lot("G1", closed=70000.0)], _invoices("G1", 10000.0),
                                  as_of=MACC_TODAY)
    assert 90.0 <= at_risk["lots"][0]["pace_pct"] < 100.0
    assert at_risk["status"] == "at_risk"
    short = commit.analyze_macc([_lot("G1", closed=70000.0)], _invoices("G1", 2000.0),
                                as_of=MACC_TODAY)
    lot = short["lots"][0]
    assert lot["status"] == "shortfall" and lot["projected_shortfall"] > 0
    assert any("milestones" in w for w in short["warnings"])


def test_macc_without_events_uses_lifetime_average_and_warns():
    # Microsoft Learn sample lot: 10,000 USD commitment, 9,899.42 remaining.
    lot = _lot("G2", original=10000.0, closed=9899.42, start="2021-03-01T00:00:00Z",
               end="2024-02-28T00:00:00Z")
    result = commit.analyze_macc([lot], as_of=date(2021, 6, 1))
    row = result["lots"][0]
    assert row["consumed_source"] == "originalAmount-closedBalance"
    assert row["consumed_to_date"] == 100.58
    assert row["forecast_basis"] == "lifetime_average"
    assert row["lifetime_monthly_burn"] == round(100.58 / (92 / commit.DAYS_PER_MONTH), 2)
    assert row["status"] == "shortfall"
    assert any("No MACC events supplied" in w for w in result["warnings"])


def test_macc_terminal_states_credit_lots_and_contributor():
    lots = [
        _lot("done", closed=0.0, status="Complete", start="2023-01-01", end="2023-12-31"),
        _lot("old", closed=500.0, status="Expired", start="2022-01-01", end="2022-12-31"),
        _lot("credit", closed=50.0, source="PromotionalCredit"),
        _lot("contrib", original=None, closed=40000.0, used=80000.0, organizationType="Contributor"),
    ]
    result = commit.analyze_macc(lots, _invoices("contrib", 15000.0), as_of=MACC_TODAY)
    by_name = {r["name"]: r for r in result["lots"]}
    assert set(by_name) == {"done", "old", "contrib"} and result["ignored_lot_count"] == 1
    assert by_name["done"]["status"] == "met"
    assert by_name["old"]["status"] == "shortfall"
    assert by_name["contrib"]["consumed_source"] == "usedAmount"
    assert by_name["contrib"]["commitment_amount"] is None
    assert by_name["contrib"]["status"] == "on_track"
    assert result["summary"]["active_lot_count"] == 1
    assert result["summary"]["commitment_amount"] is None
    assert any("Contributor" in w for w in result["warnings"])
    assert commit.analyze_macc([lots[2]], as_of=MACC_TODAY)["status"] == "none"


def test_macc_unavailable_is_not_reported_as_no_macc():
    result = analyze(as_of=MACC_TODAY, macc_lots=[_lot("G1", closed=1.0)],
                     macc_unavailable="403 on billing account lots")
    macc = result["macc"]
    assert macc["available"] is False and macc["status"] == "not_available"
    assert macc["lots"] == [] and macc["summary"] is None
    assert result["headline"]["macc_status"] == "not_available"
    assert any(w.startswith("MACC burn-down not available (403") for w in result["warnings"])
    skipped = analyze(as_of=MACC_TODAY)
    assert skipped["macc"] is None and skipped["headline"]["macc_status"] is None


# ---- v0.4.4 regressions ----------------------------------------------------------------------


def test_fully_covered_compute_is_not_diluted_by_usage_no_commitment_can_cover():
    rows = [
        {"cost": 1000.0, "chargeType": "Usage", "pricingModel": "Reservation",
         "meterCategory": "Virtual Machines"},
        {"cost": 9000.0, "chargeType": "Usage", "pricingModel": "OnDemand",
         "meterCategory": "Bandwidth"},
    ]
    result = analyze(usage_rows=rows, as_of=TODAY)
    assert result["headline"]["coverage_pct"] == 100.0
    assert result["coverage"]["coverage_pct_all_usage"] == 10.0


def test_category_with_covered_cost_is_eligible_even_when_not_in_the_default_list():
    rows = [
        {"cost": 30.0, "chargeType": "Usage", "pricingModel": "Reservation",
         "meterCategory": "Some New Service"},
        {"cost": 70.0, "chargeType": "Usage", "pricingModel": "OnDemand",
         "meterCategory": "Some New Service"},
    ]
    assert analyze(usage_rows=rows, as_of=TODAY)["coverage"]["coverage_pct"] == 30.0


def test_eligible_categories_can_be_overridden():
    rows = [{"cost": 50.0, "chargeType": "Usage", "pricingModel": "OnDemand",
             "meterCategory": "Storage"}]
    assert analyze(usage_rows=rows, as_of=TODAY)["coverage"]["coverage_pct"] is None
    custom = analyze(usage_rows=rows, as_of=TODAY, eligible_meter_categories=["storage"])
    assert custom["coverage"]["coverage_pct"] == 0.0


def test_recommendation_for_a_subscription_outside_the_boundary_is_excluded():
    inside = _sp_rec("P3Y", 720.0)
    outside = _sp_rec("P3Y", 720.0)
    outside["properties"]["subscriptionId"] = OTHER.split("/")[-1]
    by_id = _sp_rec("P3Y", 720.0)
    del by_id["properties"]["subscriptionId"]
    by_id["id"] = f"{OTHER}/providers/Microsoft.CostManagement/benefitRecommendations/x"
    result = analyze(benefit_recommendations=[inside, outside, by_id], managed_scopes=[SUB],
                     as_of=TODAY)
    assert len(result["purchases"]) == 1
    assert result["headline"]["potential_monthly_savings"] == 730.0
    assert any("outside the managed boundary" in w for w in result["warnings"])


def test_recommendation_for_the_subscription_of_a_managed_resource_group_is_kept():
    result = analyze(benefit_recommendations=[_sp_rec("P3Y", 720.0)],
                     managed_scopes=[f"{SUB}/resourceGroups/rg"], as_of=TODAY)
    assert len(result["purchases"]) == 1


def test_shared_and_single_scope_recommendations_for_one_sku_are_alternatives():
    shared = _ri_rec("P3Y", 36000.0, currency="USD")
    shared["properties"]["scope"] = "Shared"
    single = _ri_rec("P3Y", 21600.0, currency="USD")
    result = analyze(reservation_recommendations=[shared, single], as_of=TODAY)
    assert result["headline"]["potential_monthly_savings"] == 1000.0
    assert [p["scope"] for p in result["purchases"]] == ["Shared"]
