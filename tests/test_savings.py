"""Effective Savings Rate and realized-savings ledger (finops-kpi-scorecard/savings.py)."""

import importlib.util
from datetime import date
from pathlib import Path

import pytest


SKILLS = Path(__file__).resolve().parents[1] / "plugins" / "finops" / "skills"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sv = _load("finops_savings", SKILLS / "finops-kpi-scorecard" / "savings.py")

VM = "/subscriptions/000/resourceGroups/App/providers/Microsoft.Compute/virtualMachines/vm1"
DISK = "/subscriptions/000/resourceGroups/app/providers/Microsoft.Compute/disks/d1"


# ---- effective_savings_rate ----------------------------------------------------------------

def test_esr_counts_commitment_discounts_and_unused_commitment():
    result = sv.effective_savings_rate([
        {"date": "2025-05-10", "costInUSD": 700, "paygCostInUSD": 1000,
         "pricingModel": "Reservation", "chargeType": "Usage"},
        {"date": "2025-05-11", "costInUSD": 90, "payGPrice": 0.5, "quantity": 200,
         "pricingModel": "OnDemand", "chargeType": "Usage"},
        {"date": "2025-06-01", "costInUSD": 100, "paygCostInUSD": 100, "chargeType": "Usage"},
        {"date": "2025-05-12", "costInUSD": 60, "chargeType": "UnusedSavingsPlan"},
    ])
    assert result["available"] is True
    assert result["on_demand_equivalent_usd"] == 1200.0
    assert result["actual_usd"] == 950.0
    assert result["savings_usd"] == 250.0
    assert result["esr_pct"] == pytest.approx(20.8, abs=0.05)
    assert result["commitment_savings_usd"] == 300.0
    assert result["other_discount_savings_usd"] == 10.0
    assert result["unused_commitment_usd"] == 60.0
    assert [m["month"] for m in result["by_month"]] == ["2025-05", "2025-06"]
    assert result["by_month"][1]["esr_pct"] == 0.0


def test_esr_excludes_purchases_and_flags_missing_list_prices():
    result = sv.effective_savings_rate([
        {"date": "2025-05-01", "costInUSD": 5000, "chargeType": "Purchase"},
        {"date": "2025-05-02", "costInUSD": -40, "chargeType": "Refund"},
        {"date": "2025-05-03", "costInUSD": 80, "paygCostInUSD": 100, "chargeType": "Usage"},
        {"date": "2025-05-03", "costInUSD": 100, "chargeType": "Usage"},  # no list price
    ])
    assert result["rows_excluded"] == {"purchase": 1, "refund": 1}
    assert result["actual_usd"] == 180.0
    assert result["savings_usd"] == 20.0  # the row without a list price claims no saving
    assert result["list_price_coverage_pct"] == pytest.approx(44.4, abs=0.05)  # share of actual cost with a list price
    assert any("list" in w.lower() for w in result["warnings"])


def test_esr_unavailable_without_usable_rows():
    result = sv.effective_savings_rate([{"date": "2025-05-01", "costInUSD": 10,
                                         "chargeType": "Purchase"}])
    assert result["available"] is False and result["esr_pct"] is None and result["reason"]


# ---- savings_ledger ------------------------------------------------------------------------

def _first_run():
    return sv.savings_ledger(
        [],
        [{"resourceId": VM, "estMonthlySavingsUsd": 200, "source": "rightsizing"},
         {"resourceId": DISK, "estMonthlySavings": 40, "source": "waste"},
         {"estMonthlySavingsUsd": 15}],
        as_of=date(2025, 5, 1),
        resource_costs={VM: 600, DISK: 40},
    )


def test_ledger_first_run_identifies_and_counts_untracked():
    ledger = _first_run()
    assert ledger["counts"]["identified"] == 2
    assert ledger["summary"]["identified_usd"] == 240.0
    assert ledger["summary"]["realization_rate_pct"] is None
    assert ledger["untracked_findings"] == 1 and ledger["warnings"]
    vm = next(e for e in ledger["entries"] if e["source"] == "rightsizing")
    assert vm["baseline_usd"] == 600.0 and vm["first_identified"] == "2025-05-01"


def test_ledger_realizes_capped_savings_and_treats_missing_cost_as_deleted():
    second = sv.savings_ledger(_first_run()["entries"], [], as_of=date(2025, 6, 1),
                               resource_costs={VM.upper(): 300})
    by_source = {e["source"]: e for e in second["entries"]}
    assert by_source["rightsizing"]["status"] == "realized"
    assert by_source["rightsizing"]["realized_monthly_usd"] == 200.0  # $300 drop, capped
    assert by_source["waste"]["status"] == "realized"
    assert by_source["waste"]["realized_monthly_usd"] == 40.0
    assert second["summary"]["realized_monthly_usd"] == 240.0
    assert second["summary"]["realized_annualized_usd"] == 2880.0
    assert second["summary"]["realization_rate_pct"] == 100.0
    assert second["summary"]["avg_days_to_action"] == 31.0


def test_ledger_grace_period_then_not_realized():
    first = _first_run()["entries"]
    costs = {VM: 590, DISK: 40}
    within = sv.savings_ledger(first, [], as_of=date(2025, 5, 20), resource_costs=costs)
    assert {e["status"] for e in within["entries"]} == {"actioned"}
    assert within["summary"]["realization_rate_pct"] is None
    later = sv.savings_ledger(within["entries"], [], as_of=date(2025, 6, 25), resource_costs=costs)
    assert {e["status"] for e in later["entries"]} == {"not_realized"}
    assert later["summary"]["not_realized_usd"] == 240.0
    assert later["summary"]["realization_rate_pct"] == 0.0


def test_ledger_without_cost_data_stays_actioned_and_reopens_terminal_entries():
    actioned = sv.savings_ledger(_first_run()["entries"], [], as_of=date(2025, 6, 1))
    assert {e["status"] for e in actioned["entries"]} == {"actioned"}
    assert actioned["warnings"]
    realized = sv.savings_ledger(_first_run()["entries"], [], as_of=date(2025, 6, 1),
                                 resource_costs={})
    reopened = sv.savings_ledger(
        realized["entries"], [{"resourceId": DISK, "estMonthlySavingsUsd": 35, "source": "waste"}],
        as_of=date(2025, 7, 1), resource_costs={DISK: 35})
    disk = next(e for e in reopened["entries"] if e["source"] == "waste")
    assert disk["status"] == "identified" and disk["first_identified"] == "2025-07-01"
    assert disk["baseline_usd"] == 35.0
    aged = sv.savings_ledger(realized["entries"], [], as_of=date(2026, 7, 1), resource_costs={})
    assert aged["entries"] == []


def test_monthly_resource_costs_normalizes_to_30_days():
    costs = sv.monthly_resource_costs(
        [{"date": "2025-05-01", "costInUSD": 10, "resourceId": VM},
         {"date": "2025-05-02", "costInUSD": 20, "resourceId": VM.upper()},
         {"date": "2025-05-02", "costInUSD": 5}],
        days=10)
    assert costs == {VM.casefold(): 90.0}


# ---- persistence ---------------------------------------------------------------------------

def test_ledger_records_round_trip_through_the_rendered_report():
    renderer_dir = SKILLS / "finops-report-renderer"
    render = _load("finops_savings_render", renderer_dir / "render.py")
    models = _load("finops_savings_models", renderer_dir / "models.py")
    ledger = sv.savings_ledger(_first_run()["entries"], [], as_of=date(2025, 6, 1),
                               resource_costs={VM: 450})
    model = models.build_executive_value_model(
        {"quarter": "2025-Q2", "savings_ledger": ledger,
         "ledger_records": sv.ledger_records(ledger)},
        refreshed_at="2025-07-03T19:30:00Z")
    html = render.render_report(model)

    parsed = sv.parse_savings_ledger(html)
    assert parsed == sv.parse_savings_ledger("\n".join(sv.ledger_records(ledger)))
    assert [(e["source"], e["status"], e["realized_monthly_usd"]) for e in parsed] == [
        ("waste", "realized", 40.0), ("rightsizing", "realized", 150.0)]
    assert parsed[1]["resourceId"] == VM  # original casing survives the round trip
    assert sv.parse_savings_ledger("finops-savings-ledger:v1 key=x status=bogus") == []


# ---- v0.4.4 regression: one resource flagged by two skills is one saving -----------------------

_AGW = "/subscriptions/000/resourceGroups/app/providers/Microsoft.Network/applicationGateways/agw1"


def _summary(ledger):
    s = ledger["summary"]
    return s["identified_usd"], s["realized_monthly_usd"], s["realization_rate_pct"]


def test_two_findings_for_one_resource_and_source_keep_the_larger_estimate():
    findings = [{"resourceId": _AGW, "estMonthlySavings": 250.0},
                {"resourceId": _AGW.upper(), "estMonthlySavingsUsd": 200.0}]
    first = sv.savings_ledger([], findings, as_of="2026-07-01", resource_costs={_AGW: 250.0})
    assert _summary(first) == (250.0, 0.0, None)
    closed = sv.savings_ledger(first["entries"], [], as_of="2026-08-01", resource_costs={})
    assert _summary(closed) == (0.0, 250.0, 100.0)


def test_one_resource_from_two_sources_is_not_identified_or_realized_twice():
    findings = [{"resourceId": _AGW, "estMonthlySavings": 250.0, "source": "waste"},
                {"resourceId": _AGW, "estMonthlySavingsUsd": 250.0, "source": "rightsizing"}]
    first = sv.savings_ledger([], findings, as_of="2026-07-01", resource_costs={_AGW: 250.0})
    assert len(first["entries"]) == 2  # both recommendations stay visible
    assert _summary(first) == (250.0, 0.0, None)
    closed = sv.savings_ledger(first["entries"], [], as_of="2026-08-01", resource_costs={})
    # The resource cost $250: its deletion cannot realize $500.
    assert _summary(closed) == (0.0, 250.0, 100.0)
    assert closed["summary"]["newly_realized_usd"] == 250.0


def test_different_resources_still_add_up():
    findings = [{"resourceId": VM, "estMonthlySavingsUsd": 100.0},
                {"resourceId": DISK, "estMonthlySavingsUsd": 40.0}]
    ledger = sv.savings_ledger([], findings, as_of="2026-07-01")
    assert ledger["summary"]["identified_usd"] == 140.0
