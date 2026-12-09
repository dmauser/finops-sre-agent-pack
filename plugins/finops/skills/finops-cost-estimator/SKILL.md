---
name: finops-cost-estimator
description: Shift-left, pre-deployment cost estimate for Azure changes, read-only. Takes a Terraform plan (`terraform show -json`), a Bicep/ARM what-if JSON, or a simple resource list (service, SKU, region, quantity, hours), matches each resource to Azure Retail Prices API meters, and computes the monthly estimate (730 hours) and the delta against the current run-rate from UsageDetails for modified or deleted resources, using the bundled estimate.py with the runtime's sandbox Python tool. Flags resources with no or ambiguous price match as unknown (never guesses), shows reservation and savings-plan prices for awareness, and suggests cheaper regions or SKUs only when price data supports it. Use for "how much will this deployment cost", "what does this PR/plan add to our bill", "price this Terraform plan / Bicep what-if", "cheapest region for this SKU", design reviews, and FinOps "Planning & Estimating" / "Architecting & Workload Placement".
---

## When to use this skill

Use it **before** a change ships — on a pull request, a design review, or a capacity plan — to
answer "what will this cost per month and how much does it change our bill?". This is the
FinOps Framework **Planning & Estimating** capability (estimate cost before deployment) and
**Architecting & Workload Placement** (compare regions and SKUs while the design is still cheap
to change). It complements the post-deployment skills: `finops-rightsizing-advisor` and
`finops-waste-finder` optimize what already runs; `finops-commitment-advisor` sizes purchases
from actual usage.

It is read-only. It never runs `terraform plan`, `terraform apply`, a what-if, or a deployment:
the what-if API is a POST and plans need deployment credentials, so the user or the CI pipeline
produces that JSON and hands it to the agent.

## Required access

- **None** for list prices: the Azure Retail Prices API (`https://prices.azure.com/api/retail/prices`)
  is public and **unauthenticated**.
- **Cost Management Reader** on the managed scope only when a current run-rate is needed for
  modified or deleted resources (without it, deltas fall back to the list price of the
  before-state and say so).
- Read-only `az` (`RunAzCliReadCommands`) and sandbox Python: use `ExecutePythonCode` when
  available, otherwise `RunInTerminal` with `python3`. No POST/write APIs are used.

## Procedure

### Step 0 — Resolve the managed boundary

First load `finops-managed-scope` and follow its `scope.py` procedure to dynamically GET and validate
the current agent `managedResources`. Do this before every FinOps request; do not reuse a prior list.
Use the validated managed scopes, expanded to their descendant subscriptions/resource groups/resources,
as the default and only scheduled boundary. Scheduled runs are fail-closed with no override. For an
interactive resource named outside that boundary (for example a what-if `resourceId` or a Terraform
`before.id` in another subscription), disclose the mismatch and wait for explicit confirmation in a
subsequent user turn before any broader Azure query. Broad RBAC never expands scope.

List prices are not scoped data, so pricing a plan needs no Azure query. The run-rate in Step 4
is scoped: pull UsageDetails independently for each effective scope that contains a modified or
deleted resource, keep only resource ids inside the expanded boundary, and report included
scopes, excluded resources, and unattributed cost rows. A modified resource outside the boundary
is priced from its before-state list price only.

### Step 1 — Get the change set

Accept one of these inputs (ask the user for it when missing; do not generate it):

| Input | How the user produces it | Parser |
| --- | --- | --- |
| Terraform plan | `terraform plan -out tfplan && terraform show -json tfplan > plan.json` | `parse_terraform_plan(plan)` |
| Bicep/ARM what-if | `az deployment group what-if ... --no-pretty-print -o json > whatif.json` (or `sub`/`mg` scope) | `parse_what_if(what_if)` |
| Resource list | JSON list of `{name, service_name, sku, region, quantity, hours, os, meter_name, product_name, monthly_usage, action, before}` | `normalize_resource_list(items)` |

Automatic mapping covers compute that dominates most bills: virtual machines
(`azurerm_linux/windows_virtual_machine`, `azurerm_virtual_machine`,
`Microsoft.Compute/virtualMachines`), scale sets, and AKS node pools (priced as VMs per pool;
control plane and OS disks are listed as assumptions). Windows license type with Azure Hybrid
Benefit is priced at the Linux rate. Any other type is returned as `unmapped` — never priced by
guesswork. To price it, add a resource-list line with the Retail Prices `serviceName`,
`armSkuName` (`sku`), region, and, for non-hourly meters, `monthly_usage` in the meter's unit.
No-op, read, `NoChange`, and `Ignore` entries are skipped because they do not change cost.

```
read_skill_file(skill_name="finops-cost-estimator", file_path="estimate.py")
```

### Step 2 — Fetch retail prices

```python
from estimate import parse_terraform_plan, price_queries
changes = parse_terraform_plan(plan)   # or parse_what_if(...) / normalize_resource_list(...)
queries = price_queries(changes, currency="USD", include_other_regions=False,
                        alternative_skus=None)   # e.g. {"Standard_D4s_v5": ["Standard_D4as_v5"]}
```

Each query is an OData `$filter` on `serviceName`, `armSkuName`, `armRegionName`, and
`priceType eq 'Consumption'` (plus a `priceType eq 'Reservation'` query for awareness), already
URL-encoded against `api-version=2023-01-01-preview` — the version that returns the
`savingsPlan` array. Filter values are case-sensitive (`'Virtual Machines'`, not
`'virtual machines'`). Fetch every query read-only:

```bash
az rest --method get --skip-authorization-header --url "<query.url>"
```

Each response has `Items` (up to 1,000 rows) and `NextPageLink`. Follow `NextPageLink` with the
same command until it is null, keep each query's pages in order, and never mix pages between
queries. If the agent runtime exposes the Azure MCP `pricing` tool, it may be used instead of
`az rest` to fetch the same Retail Prices rows; pass its rows through unchanged. Do not use
the Azure Pricing Calculator, web pages, or remembered prices.

Set `include_other_regions=True` only when the user asks about placement (it drops the region
clause, so the response lists the same SKU in every region and is larger). Pass
`alternative_skus` only with candidates the user or a skill such as `finops-rightsizing-advisor`
proposed; the estimator does not infer SKU equivalence.

### Step 3 — Estimate (bundled estimate.py, in-sandbox)

```python
from estimate import collect_price_pages, estimate
prices = collect_price_pages(*page_chains)          # one ordered page list per query
result = estimate(
    changes,
    prices["items"],
    current_costs=current_costs,                     # Step 4, or None
    currency="USD",
    alternative_skus=None,
    min_savings_pct=5.0,
    price_data_complete=prices["complete"],
)
```

| Rule | Behavior |
| --- | --- |
| Price match | Exactly one current `Consumption` meter for `serviceName` + `armSkuName` + region, tier 0, excluding Spot/Low Priority and (for VMs) the other OS. Primary-region rows win; the latest `effectiveStartDate` wins per meter. |
| No match / several prices | `unknown` with the reason (add `meter_name` or `product_name` to disambiguate). Never guessed. |
| Monthly | Hourly meters × `hours` (default 730) × `quantity`; daily/monthly meters pro-rated; other units need `monthly_usage`, otherwise `unknown`. |
| Delta | `after − baseline`. For an update or replace the baseline is the before-state list price (`baseline_source: list_price`), so a change that keeps the SKU nets to zero even when the resource is discounted or reserved; the UsageDetails run-rate is reported as `current_run_rate` and becomes the baseline (`usage_details`) for a delete or when the before-state cannot be priced. Create has a zero baseline; delete has a zero after. |
| Commitments | `savingsPlan` hourly rates and `Reservation` term prices (term total ÷ months) for the after-state, for awareness only; never subtracted. |
| Alternatives | Same SKU in other regions, or caller-supplied SKUs in the same region, only when supplied rows show at least `min_savings_pct` savings; top 3 per line. |

### Step 4 — Current run-rate for modified or deleted resources (recommended)

For each effective scope that contains an `update`, `replace`, or `delete` resource, use the
canonical UsageDetails pull from `finops-managed-scope` (`metric=AmortizedCost`, trailing ~30 days),
persist the page envelopes, and run `prepare_usage_details(...)`. Build
`current_costs = costs_by_resource(included_rows)` (from `usage.py`) and pass it to `estimate`.
The estimator matches by ARM id (what-if `resourceId`, Terraform `change.before.id`, or a
resource-list `id`), then by address. Multi-pool AKS lines use list prices because node cost
lands on node-resource-group scale sets, not the cluster id. If the pull is partial, label the
deltas "partial — cost pull truncated".

### Step 5 — Report

Lead with `headline.monthly_delta` (the change to the monthly bill) and
`headline.monthly_estimate_after_change`, in `currency`, and state whether `headline.complete`
is true. Show a table: resource, action, before → after SKU/region/quantity, after monthly,
baseline and its source, delta, and status. List `unknown` and `unmapped` lines separately
with their reasons — they are excluded from totals, so never present the total as complete when
they exist. Then show, clearly labelled as optional, the best commitment option per line
(`commitment_options`, "if this runs steadily for the full term") and any `alternatives` with
their caveats. Include the `disclaimer`: retail list prices, before negotiated EA/MCA
discounts, credits, and taxes. Report excluded resources and any warnings.

Recommend only — do not run plans, what-if, or deployments, and do not modify resources.
Read-only only. Do not use any write/POST Azure operations.

## Notes

- Estimates are pre-deployment forecasts, not savings: never present a commitment or
  alternative figure as realized savings, and never sum alternatives with commitment options.
- Usage-based services (storage transactions, egress, Log Analytics ingestion, AI tokens)
  depend on workload volume; ask for `monthly_usage` rather than assuming it.
- Reservation rows in the Retail Prices API carry the whole-term price even though the unit
  says "1 Hour"; `estimate.py` spreads it over the term. Windows reservations cover compute only.
- Sources: Azure Retail Prices REST API
  (https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices);
  FinOps Framework capabilities Planning & Estimating and Architecting & Workload Placement
  (https://learn.microsoft.com/en-us/cloud-computing/finops/framework/finops-framework).
  Last reviewed: 2026-12-02.
