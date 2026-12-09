# Cost estimator example

Run from the repository root. The plan is a trimmed `terraform show -json` document and the
price rows are illustrative fixtures shaped like Azure Retail Prices API `Items` (not current
list prices). Live runs fetch the rows returned by `price_queries(...)` and follow every
`NextPageLink` before calling `estimate(...)`.

```python
import importlib.util
from pathlib import Path

path = Path("plugins/finops/skills/finops-cost-estimator/estimate.py")
spec = importlib.util.spec_from_file_location("estimate", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

plan = {"resource_changes": [
    {"address": "azurerm_linux_virtual_machine.api", "type": "azurerm_linux_virtual_machine",
     "change": {"actions": ["create"], "before": None,
                "after": {"size": "Standard_D4s_v5", "location": "East US"}}},
    {"address": "azurerm_linux_virtual_machine_scale_set.web",
     "type": "azurerm_linux_virtual_machine_scale_set",
     "change": {"actions": ["update"],
                "before": {"sku": "Standard_D2s_v5", "instances": 2, "location": "eastus"},
                "after": {"sku": "Standard_D4s_v5", "instances": 3, "location": "eastus"}}},
    {"address": "azurerm_resource_group.app", "type": "azurerm_resource_group",
     "change": {"actions": ["create"], "before": None, "after": {"location": "eastus"}}},
]}


def vm(sku, region, price, product="Virtual Machines Dsv5 Series", kind="Consumption", **extra):
    return {"currencyCode": "USD", "serviceName": "Virtual Machines", "armSkuName": sku,
            "armRegionName": region, "productName": product, "meterName": sku[9:].replace("_", " "),
            "meterId": f"{sku}-{region}-{product}-{kind}-{extra.get('reservationTerm', '')}",
            "type": kind, "unitOfMeasure": "1 Hour", "retailPrice": price,
            "tierMinimumUnits": 0, "isPrimaryMeterRegion": True, **extra}


pages = [[{"Items": [
    vm("Standard_D4s_v5", "eastus", 0.192, savingsPlan=[
        {"term": "1 Year", "retailPrice": 0.1306}, {"term": "3 Years", "retailPrice": 0.0874}]),
    vm("Standard_D4s_v5", "eastus", 0.376, product="Virtual Machines Dsv5 Series Windows"),
    vm("Standard_D4s_v5", "eastus", 1009.0, kind="Reservation", reservationTerm="1 Year"),
    vm("Standard_D4s_v5", "eastus", 1946.0, kind="Reservation", reservationTerm="3 Years"),
    vm("Standard_D4s_v5", "westus3", 0.176),
    vm("Standard_D2s_v5", "eastus", 0.096),
], "NextPageLink": None}]]

prices = module.collect_price_pages(*pages)
changes = module.parse_terraform_plan(plan)
result = module.estimate(
    changes,
    prices["items"],
    current_costs={"azurerm_linux_virtual_machine_scale_set.web": 150.00},
    price_data_complete=prices["complete"],
)

headline = result["headline"]
assert headline["monthly_estimate_after_change"] == 560.64
assert headline["monthly_delta"] == 420.48
assert headline["unmapped_count"] == 1 and headline["complete"] is False
assert [line["status"] for line in result["lines"]] == ["priced", "priced", "unmapped"]
assert result["lines"][0]["baseline_source"] == "list_price"
assert result["lines"][0]["current_run_rate"] == 150.0
assert result["lines"][1]["alternatives"][0]["region"] == "westus3"
```

Representative output (abridged):

```json
{
  "currency": "USD",
  "hours_per_month": 730,
  "headline": {
    "line_count": 3,
    "priced_count": 2,
    "unknown_count": 0,
    "unmapped_count": 1,
    "complete": false,
    "monthly_estimate_after_change": 560.64,
    "monthly_delta": 420.48,
    "commitment_awareness_monthly_savings": 344.41,
    "alternative_monthly_savings": 46.72
  },
  "lines": [
    {"address": "azurerm_linux_virtual_machine_scale_set.web", "action": "update",
     "status": "priced", "before": {"sku": "Standard_D2s_v5", "quantity": 2.0, "monthly": 140.16},
     "after": {"sku": "Standard_D4s_v5", "quantity": 3.0, "monthly": 420.48},
     "current_run_rate": 150.0, "baseline_source": "list_price", "delta_monthly": 280.32,
     "commitment_options": [
       {"kind": "reservation", "term": "3 Years", "monthly": 162.17,
        "monthly_savings_vs_on_demand": 258.31, "savings_pct": 61.4}],
     "alternatives": [
       {"kind": "region", "region": "westus3", "sku": "Standard_D4s_v5", "monthly": 385.44,
        "monthly_savings": 35.04, "savings_pct": 8.3}]},
    {"address": "azurerm_linux_virtual_machine.api", "action": "create", "status": "priced",
     "after": {"sku": "Standard_D4s_v5", "region": "eastus", "monthly": 140.16},
     "delta_monthly": 140.16},
    {"address": "azurerm_resource_group.app", "action": "create", "status": "unmapped",
     "reason": "resource type is not mapped for automatic pricing; price it as a resource-list line with service_name, sku, and region"}
  ],
  "warnings": []
}
```
