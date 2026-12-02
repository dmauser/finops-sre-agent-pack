"""Layer-1 unit tests for the pre-deployment cost estimator (offline, deterministic, no Azure)."""

import importlib.util
from pathlib import Path
from urllib.parse import unquote

import pytest

_PATH = (
    Path(__file__).resolve().parent.parent
    / "plugins" / "finops" / "skills" / "finops-cost-estimator" / "estimate.py"
)
_spec = importlib.util.spec_from_file_location("estimate", _PATH)
est = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(est)


def _row(sku="Standard_D4s_v5", region="eastus", price=0.192, product="Virtual Machines Dsv5 Series",
         kind="Consumption", meter=None, **extra):
    return {
        "currencyCode": "USD", "serviceName": "Virtual Machines", "armSkuName": sku,
        "armRegionName": region, "productName": product, "meterName": meter or sku,
        "meterId": f"{sku}|{region}|{product}|{kind}|{meter}|{extra.get('reservationTerm')}",
        "type": kind, "unitOfMeasure": "1 Hour", "retailPrice": price, "tierMinimumUnits": 0,
        **extra,
    }


def _line(**fields):
    base = {"name": "vm1", "service_name": "Virtual Machines", "sku": "Standard_D4s_v5",
            "region": "eastus", "os": "linux"}
    base.update(fields)
    return base


def test_prices_hourly_meter_at_730_hours_and_ignores_spot_and_windows_rows():
    rows = [
        _row(),
        _row(price=0.05, meter="D4s v5 Spot"),
        _row(price=0.376, product="Virtual Machines Dsv5 Series Windows"),
    ]
    result = est.estimate(est.normalize_resource_list([_line(quantity=2)]), rows)

    line = result["lines"][0]
    assert line["status"] == "priced"
    assert line["after"]["monthly"] == pytest.approx(0.192 * 730 * 2, abs=0.01)
    assert result["headline"]["complete"] is True


def test_ambiguous_price_match_is_unknown_never_guessed():
    rows = [_row(meter="D4s v5"), _row(price=0.25, meter="D4s v5 Premium")]
    result = est.estimate(est.normalize_resource_list([_line()]), rows)

    line = result["lines"][0]
    assert line["status"] == "unknown"
    assert line["after"]["monthly"] is None
    assert "ambiguous" in line["reason"]
    assert result["headline"]["monthly_delta"] == 0
    assert result["headline"]["complete"] is False

    disambiguated = est.estimate(est.normalize_resource_list([_line(meter_name="D4s v5")]), rows)
    assert disambiguated["lines"][0]["after"]["monthly"] == pytest.approx(140.16)


def test_missing_price_and_usage_meter_without_volume_are_unknown():
    gb_row = {**_row(sku="Hot_LRS", price=0.02), "serviceName": "Storage", "unitOfMeasure": "1 GB/Month"}
    items = [
        _line(name="nomatch", sku="Standard_X99"),
        {"name": "blob", "service_name": "Storage", "sku": "Hot_LRS", "region": "eastus"},
        {"name": "blob2", "service_name": "Storage", "sku": "Hot_LRS", "region": "eastus",
         "monthly_usage": 500},
    ]
    result = est.estimate(est.normalize_resource_list(items), [_row(), gb_row])
    by_name = {line["address"]: line for line in result["lines"]}

    assert by_name["nomatch"]["reason"] == "no matching retail price row"
    assert "monthly_usage" in by_name["blob"]["reason"]
    assert by_name["blob2"]["after"]["monthly"] == pytest.approx(10.0)
    assert result["headline"]["unknown_count"] == 2


def test_terraform_update_delta_prefers_usage_run_rate_by_arm_id():
    vm_id = "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Compute/virtualMachineScaleSets/web"
    plan = {"resource_changes": [
        {"address": "azurerm_linux_virtual_machine_scale_set.web",
         "type": "azurerm_linux_virtual_machine_scale_set",
         "change": {"actions": ["update"],
                    "before": {"id": vm_id, "sku": "Standard_D2s_v5", "instances": 2, "location": "East US"},
                    "after": {"sku": "Standard_D4s_v5", "instances": 2, "location": "East US"}}},
        {"address": "azurerm_linux_virtual_machine.old", "type": "azurerm_linux_virtual_machine",
         "change": {"actions": ["delete"], "before": {"size": "Standard_D2s_v5", "location": "eastus"},
                    "after": None}},
        {"address": "azurerm_resource_group.rg", "type": "azurerm_resource_group",
         "change": {"actions": ["no-op"], "before": {}, "after": {}}},
    ]}
    rows = [_row(), _row(sku="Standard_D2s_v5", price=0.096)]
    result = est.estimate(est.parse_terraform_plan(plan), rows,
                          current_costs={vm_id.upper(): 100.0})
    by_name = {line["address"]: line for line in result["lines"]}

    web = by_name["azurerm_linux_virtual_machine_scale_set.web"]
    assert web["baseline_source"] == "usage_details"
    assert web["delta_monthly"] == pytest.approx(280.32 - 100.0)
    old = by_name["azurerm_linux_virtual_machine.old"]
    assert old["baseline_source"] == "list_price"
    assert old["delta_monthly"] == pytest.approx(-70.08)
    assert len(result["lines"]) == 2


def test_what_if_aks_pools_and_unmapped_types():
    cluster = "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.ContainerService/managedClusters/aks"
    what_if = {"changes": [
        {"resourceId": cluster, "changeType": "Create", "after": {
            "type": "Microsoft.ContainerService/managedClusters", "location": "eastus",
            "properties": {"agentPoolProfiles": [
                {"name": "system", "vmSize": "Standard_D2s_v5", "count": 3},
                {"name": "user", "vmSize": "Standard_D4s_v5", "minCount": 2, "maxCount": 5}]}}},
        {"resourceId": "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Web/serverfarms/plan",
         "changeType": "Create", "after": {"type": "Microsoft.Web/serverfarms", "location": "eastus"}},
        {"resourceId": "x", "changeType": "NoChange"},
    ]}
    result = est.estimate(est.parse_what_if(what_if), [_row(), _row(sku="Standard_D2s_v5", price=0.096)])
    by_name = {line["address"]: line for line in result["lines"]}

    assert by_name[f"{cluster}[system]"]["after"]["monthly"] == pytest.approx(0.096 * 730 * 3)
    user = by_name[f"{cluster}[user]"]
    assert user["after"]["quantity"] == 2
    assert any("minCount" in note for note in user["assumptions"])
    assert result["headline"]["unmapped_count"] == 1
    assert result["headline"]["complete"] is False


def test_commitments_are_awareness_only_and_alternatives_need_price_support():
    rows = [
        _row(savingsPlan=[{"term": "1 Year", "retailPrice": 0.13}]),
        _row(kind="Reservation", price=1009.0, reservationTerm="1 Year"),
        _row(region="westus3", price=0.176),
        _row(region="centralus", price=0.19),  # below the 5% threshold
        _row(sku="Standard_D4as_v5", price=0.172),
    ]
    result = est.estimate(est.normalize_resource_list([_line()]), rows,
                          alternative_skus={"standard_d4s_v5": ["Standard_D4as_v5"]})
    line = result["lines"][0]

    assert line["after"]["monthly"] == pytest.approx(140.16)
    assert result["headline"]["monthly_delta"] == pytest.approx(140.16)
    kinds = {(o["kind"], o["term"]): o["monthly"] for o in line["commitment_options"]}
    assert kinds == {("savings_plan", "1 Year"): pytest.approx(94.9),
                     ("reservation", "1 Year"): pytest.approx(84.08)}
    assert [(a["kind"], a["region"], a["sku"]) for a in line["alternatives"]] == [
        ("sku", "eastus", "Standard_D4as_v5"), ("region", "westus3", "Standard_D4s_v5")]


def test_price_queries_and_page_collection():
    changes = est.normalize_resource_list([_line(region="East US")])
    queries = est.price_queries(changes, include_reservations=True)
    filters = [q["filter"] for q in queries]
    assert filters == [
        "serviceName eq 'Virtual Machines' and armSkuName eq 'Standard_D4s_v5' and "
        "armRegionName eq 'eastus' and priceType eq 'Consumption'",
        "serviceName eq 'Virtual Machines' and armSkuName eq 'Standard_D4s_v5' and "
        "armRegionName eq 'eastus' and priceType eq 'Reservation'",
    ]
    assert unquote(queries[0]["url"]).startswith(
        "https://prices.azure.com/api/retail/prices?api-version=2023-01-01-preview&currencyCode='USD'")
    assert est.build_price_filter("O'Brien") == "serviceName eq 'O''Brien' and priceType eq 'Consumption'"

    row = _row()
    done = est.collect_price_pages([{"Items": [row], "NextPageLink": "next"}, {"Items": [row], "NextPageLink": None}])
    assert done["complete"] is True and done["items"] == [row]
    partial = est.collect_price_pages([{"Items": [row], "NextPageLink": "next"}])
    assert partial["complete"] is False
    assert est.estimate([], partial["items"], price_data_complete=False)["headline"]["complete"] is False


def test_rejects_mixed_currencies_and_invalid_hours():
    with pytest.raises(ValueError, match="mix currencies"):
        est.estimate([], [_row(), {**_row(), "currencyCode": "EUR", "meterId": "eur"}])
    with pytest.raises(ValueError, match="hours"):
        est.estimate(est.normalize_resource_list([_line(hours=800)]), [_row()])


def test_parse_unit():
    assert est.parse_unit("1 Hour") == (1.0, "hour")
    assert est.parse_unit("100 Hours") == (100.0, "hour")
    assert est.parse_unit("1/Month") == (1.0, "month")
    assert est.parse_unit("10K") == (10000.0, "other")
    assert est.parse_unit("1 GB/Month") == (1.0, "other")
