---
name: finops-cost-allocation
description: Showback / cost allocation for Azure, read-only. Joins per-resource monthly cost (modern Consumption UsageDetails) with resource tags (Resource Graph) to attribute spend to an owner dimension (team / env / service / costCenter / app / owner), then surfaces the spend that has no owner — an explicit unallocated bucket, a ranked untagged-resource list, and tag-hygiene flags — using the bundled allocate.py with the runtime's sandbox Python tool. Also gives a Licensing & SaaS view of third-party Marketplace spend (publisher / offer / plan, owner, month-over-month, unowned SaaS) and reads FOCUS 1.0–1.3 export rows. Use for "who owns this bill", showback/chargeback prep, finding untagged spend, and "what are we spending on Marketplace / SaaS".
---

## When to use this skill

Use it when the user wants to **attribute Azure spend to an owner** (team, environment, service,
cost center, app, or owner) — a showback breakdown, chargeback preparation, or a hunt for **untagged
spend that has no owner**. It answers "who/what is this bill for?" and "how much spend is
unattributable?" It is read-only and recommends tagging actions only; it never changes tags.

For cost *spikes* and their cause use `finops-cost-anomaly-detection`; for rightsizing / idle waste
use `finops-rightsizing-advisor`.

## Required access

- **Cost Management Reader** on the subscription (UsageDetails returns no cost values without it; EA rows use billing-currency `cost`) and **Reader** for
  Resource Graph tags.
- Read-only `az` (`RunAzCliReadCommands`) and sandbox Python: use `ExecutePythonCode` when
  available, otherwise `RunInTerminal` with `python3`. No POST/write APIs are used.

## Scope

Attributes any resource that lands a cost line item in Consumption UsageDetails — the allocation is
**service-agnostic** (it works off cost + tags, not a hard-coded resource list). It is also
**tag-generic**: it groups by whatever tag keys exist in your data (a **tag inventory**) and treats
`team / env / service / costCenter / app / owner` as a *recommended* set to report coverage against —
not a hard-coded filter. Shared or untaggable cost (session pools, networking, shared clusters) is
**never force-allocated**: cost with no value for the requested dimension is kept in an explicit
**unallocated** bucket. A resource with **no tags at all** is listed as **untagged** for follow-up
(having *some* tag but not the requested dimension is unallocated, not untagged). Cross-charging
exports and management-group rollups are out of scope here until needed.

## Procedure

### Step 0 — Resolve the managed boundary

First load `finops-managed-scope` and follow its `scope.py` procedure to dynamically GET and validate
the current agent `managedResources`; never reuse cached scope. Managed scopes and expanded descendants
are the default boundary. Scheduled runs are strict/fail-closed with no override. An interactive named
outside-scope target requires disclosure and explicit confirmation in a subsequent turn before any
broader query. Broad RBAC never silently expands scope.

Pull UsageDetails independently for each effective scope where supported, with independent pagination
and completeness tracking. De-duplicate overlapping line items and filter attributable resource ids
against the boundary. Query Resource Graph once per unique effective subscription, always using
`--subscriptions`; if only specific RGs are managed in that subscription, query each unique RG with
the exact case-insensitive predicate and client-side ARM-prefix filter below. De-duplicate overlapping
results and retain only in-bound resources. Preserve cost rows with no usable resource/scope identity as `unattributed` rather than
assigning them. Report included scopes, excluded rows/resources, unattributed cost, unsupported scopes,
and partial/failed coverage.

### Step 1 — Pull per-resource monthly cost

Follow the canonical Consumption UsageDetails transport contract in `finops-managed-scope` over the
trailing ~30 days. This skill's projection must explicitly retain `tags`:

```
--query "{value: value[].{id: id, date: properties.date, cost: properties.costInUSD, costInBillingCurrency: properties.costInBillingCurrency, billingCost: properties.cost, billingCurrencyCode: properties.billingCurrencyCode, billingCurrency: properties.billingCurrency, chargeType: properties.chargeType, subscriptionId: properties.subscriptionId, resourceGroup: properties.resourceGroup, instanceName: properties.instanceName, resourceId: properties.resourceId, tags: tags}, nextLink: nextLink}"
```

After managed-scope filtering, aggregate `cost` by resource id into
`{resourceId: monthly_usd}` with case-insensitive ids. Resource Graph in Step 2 remains the source
for the current resource tag map used by `allocate_costs`.

Perform the page merge and managed-scope filtering with `finops-managed-scope`'s
`prepare_usage_details(...)`, then pass only `included_rows` into the allocation input transform.
Do not concatenate, de-duplicate, or scope-filter pages in model reasoning.

### Step 2 — Pull resource tags (Resource Graph)

```bash
az graph query \
  --subscriptions <EFFECTIVE_SUBSCRIPTION_ID> \
  -q "Resources | project id, tags" \
  --first 1000 \
  -o json
```

For an RG-only managed scope, use:

```bash
az graph query \
  --subscriptions <EFFECTIVE_SUBSCRIPTION_ID> \
  -q "Resources | where resourceGroup =~ '<EFFECTIVE_RESOURCE_GROUP>' | project id, tags" \
  --first 1000 \
  -o json
```

Then keep only ids whose normalized ARM prefix is exactly
`/subscriptions/<effective_subscription_id>/resourcegroups/<effective_resource_group>/`.
Paginate with `--skip-token` until empty (Resource Graph caps at 1000 rows/page), retaining the same
`--subscriptions`, RG predicate, and client-side filter on every page. Flatten to
`{resourceId: {tagKey: tagVal}}`. Keep the raw tag values as-is — the ranker normalizes case and
flags variant spellings itself.

### Step 3 — Allocate (bundled allocate.py, in-sandbox)

Read the module and run it — do **not** re-implement the logic in the prompt:

```
read_skill_file(skill_name="finops-cost-allocation", file_path="allocate.py")
```

```python
from allocate import allocate_costs, choose_dimension
pick = choose_dimension(costs, tags)   # same inherited_tags= as below when you use inheritance
result = allocate_costs(
    costs=costs,               # from Step 1  {resourceId: monthly_usd}
    tags=tags,                 # from Step 2  {resourceId: {tagKey: tagVal}}
    dimension=pick["dimension"],  # or the key the user asked for: team / owner / costCenter / app / service / env
)
```

Unless the user names a dimension, use `choose_dimension`: it scores the ownership keys
(`team / owner / costCenter / app / service`, in that order on ties) by the spend each allocates and
returns the best one with its `reason` and per-key `candidates`. Report that reason, so a 0% for a
`team` tag nobody uses is never presented as the allocation result. `env` is a recommended tag but
not an owner, so it is never chosen automatically.

`allocate_costs` handles all grouping and governance:

- **groups**: spend per owner value for the requested `dimension`, ranked by dollars, with `pct` of
  total and `resource_count`. Values are grouped case-insensitively; the most costly raw spelling is
  shown.
- **unallocated**: cost of resources with **no value for the requested dimension** — kept as its own
  bucket (never spread onto tagged owners) with `monthly_usd`, `pct`, and the top resources.
- **untagged_resources** / **untagged_usd**: resources with **no tags at all** — the tagging backlog,
  ranked by cost.
- **tag_inventory**: every tag key present in the data with the `resource_count` and `cost_usd` it
  covers, ranked by cost — the "group by the ones we have" view (includes non-recommended keys).
- **recommended_coverage** / **missing_recommended**: for each recommended ownership key
  (`team / env / service / costCenter / app / owner`, overridable via `recommended_keys`), whether it
  is `present` and the cost/resource share it covers; `missing_recommended` lists the ones with no
  usage — an adopt-these-tags recommendation.
- **tag_hygiene**: owner values that collapse to the same group under normalization (e.g. `Prod` vs
  `production`) with the cost each variant carries — these otherwise split one owner's spend.

Run it once per dimension the user cares about (e.g. `team` and `env`).

#### Optional: tag inheritance (`inherited_tags`)

Mirrors Azure Cost Management **tag inheritance**: when a resource lacks the dimension tag, use its
resource group's tag, then its subscription's tag; a tag on the resource itself always wins. Pull the
scope tags read-only (`az group list --query "[].{id:id, tags:tags}"` and
`az account show --query "{id:id, tags:tags}"` — or Resource Graph `ResourceContainers`) and pass
`{scopeId: {tagKey: tagVal}}` (ids matched case-insensitively):

```python
result = allocate_costs(costs, tags, dimension="team", inherited_tags={
    "/subscriptions/<SUB>/resourceGroups/<RG>": {"team": "payments"},
    "/subscriptions/<SUB>": {"team": "platform"},
})
```

Output gains `inherited_usd`, per-group `inherited_usd`, and
`inheritance: {enabled, allocated_via_inheritance_usd, resource_count}`. Inheritance only fills the
dimension grouping: `tag_inventory`, coverage, and `untagged_resources` still reflect each resource's
**own** tags (so the tagging backlog stays honest); untagged entries filled by inheritance carry
`inherited_owner` / `inherited_from` (`resourceGroup` | `subscription`). With `inherited_tags=None`
(default) results are unchanged. Report inherited spend as "allocated via inheritance" so owners know
it was not tagged at the resource. Also recommend turning on native Cost Management tag inheritance
(EA/MCA/MPA only; current month only; 8–24 h). The details are in
[microsoft-allocation-guidance.md](microsoft-allocation-guidance.md).

#### Optional: shared-cost split (`shared`)

For platform cost everyone uses (hub networking, shared AKS, Log Analytics), identify shared
resources by id and/or tag and redistribute their cost across the allocated owner groups:

```python
result = allocate_costs(costs, tags, dimension="team", shared={
    "resource_ids": ["/subscriptions/<SUB>/resourceGroups/hub/providers/Microsoft.Network/azureFirewalls/fw"],
    "tag": {"key": "shared", "value": "true"},       # optional; omit "value" to match any value
    "method": "proportional",                        # | "even" | "fixed"
    "weights": {"payments": 0.6, "search": 0.4},     # only for "fixed"
})
```

- Shared resources are removed from direct allocation (they appear in neither `groups` nor
  `unallocated`). `proportional` (default) splits by each group's direct cost, `even` splits equally,
  `fixed` uses the given weights (normalized over owners that exist; others get nothing).
- Each group gains `direct_usd`, `shared_usd`, `fully_loaded_usd`. **`monthly_usd` stays the
  direct amount** for backward compatibility — use `fully_loaded_usd` for chargeback.
- `shared_costs: {total_usd, method, resources, distribution: [{owner, shared_usd}], undistributed_usd}`.
  The unallocated bucket is never a recipient. If there are no recipient groups (or no `fixed`
  weight matches), the cost stays in `undistributed_usd` (also top-level).
- `allocated_usd` is the fully-loaded allocated amount, so
  `sum(fully_loaded_usd) + unallocated_usd + undistributed_usd == total_usd` (to rounding).

#### Optional: month-over-month variance (`month_over_month`)

Pull two monthly windows (same Step 1 procedure, each aggregated to `{resourceId: usd}`) and run:

```python
from allocate import month_over_month
# rg_tags: the same {scopeId: {tagKey: tagVal}} passed to allocate_costs (or None)
mom = month_over_month(current_costs, previous_costs, dimension_tags=tags, dimension="team",
                       min_delta_usd=10.0, top_n=25, inherited_tags=rg_tags)
```

Returns `current_usd`, `previous_usd`, `delta_usd`, `delta_pct`, `by_owner` variance (same
case-insensitive tag lookup and the same `inherited_tags` fallback as `allocate_costs`, so owners
match the allocation view; missing owner -> `(unallocated)`), and `movers` split into `new`
(only in current), `removed` (only in previous), `increased`, `decreased` — each with
`previous_usd`, `current_usd`, `delta_usd`, `delta_pct`, sorted by absolute delta and filtered by
`min_delta_usd`. `bridge` buckets (`new_usd`, `removed_usd`, `increased_usd`, `decreased_usd`,
`below_threshold_usd`) cover every resource and sum to `delta_usd` — use it for variance commentary.
Splitting a mover into **price vs usage** effects is out of scope (it needs quantity and unit price
per meter); state that when asked.

#### Optional: Licensing & SaaS view — Marketplace spend (`marketplace_spend`)

FinOps Framework capability **Licensing & SaaS** (Optimize domain): third-party software bought
through Microsoft Marketplace (SaaS subscriptions, VM-image software, managed apps) is billed on the
Azure invoice but often has no owner tag, because SaaS resources (`Microsoft.SaaS/resources`) are
created outside normal deployment pipelines. Label this spend as the **SaaS** FinOps Scope when the
organization tracks Framework Scopes (Public Cloud, SaaS, Licensing, Data Center, AI, …) separately.

Run the Step 1 UsageDetails pull with a projection that also keeps the publisher columns (missing
properties come back `null`, which is harmless):

```
--query "{value: value[].{id: id, date: properties.date, cost: properties.costInUSD, costInBillingCurrency: properties.costInBillingCurrency, chargeType: properties.chargeType, resourceId: properties.resourceId, publisherType: properties.publisherType, publisherName: properties.publisherName, planName: properties.planName, productOrderName: properties.productOrderName, product: properties.product, productName: properties.productName, tags: tags}, nextLink: nextLink}"
```

Pass the managed-scope `included_rows` (and, for month-over-month, the previous month's rows):

```python
from allocate import marketplace_spend
mkt = marketplace_spend(rows, previous_rows=prev_rows, tags=tags, dimension=pick["dimension"],
                        inherited_tags=rg_tags)
result["marketplace"] = mkt
```

- **Detection** (`is_marketplace`): `publisherType == "Marketplace"` (Cost Management) or
  `x_PublisherCategory == "Vendor"` (Microsoft FOCUS export) is decisive; otherwise a publisher that
  is not Microsoft — FOCUS 1.3+ `ServiceProviderName`, else `PublisherName` — counts, because
  Microsoft documents `PublisherType` as `Azure` for EA and pay-as-you-go rows. `ProviderName` and
  `InvoiceIssuerName` are never used: Microsoft sets them to `Microsoft` on Marketplace rows too.
- **Grouping**: publisher → offer (`productOrderName` / `x_SkuOrderName` / `product` /
  `ProductName` / FOCUS `ChargeDescription`) → plan (`planName` / `x_SkuPlanName`).
- **Owner**: Resource Graph tag → the row's own `tags` → `inherited_tags`, the same precedence as
  `allocate_costs`. Spend with no owner is `unowned_usd` and gets an `unowned` flag — call it out as
  the SaaS tagging backlog (assign an owner tag on the SaaS resource or its resource group).
- **Charge handling**: only FOCUS `ChargeCategory` `Usage` and `Purchase` count; Marketplace
  `Credit` / `Tax` / `Adjustment` go to `excluded_usd`. Refunds (`ChargeClass` `Correction`) stay in
  spend and are also summed in `corrections_usd`.
- **Month over month**: with `previous_rows`, each offer gets `previous_usd`, `delta_usd`,
  `delta_pct`, and `change` (`new` / `removed` / `increased` / `decreased` / `flat` below
  `min_delta_usd`); `new_offer` and `increase` (≥ `increase_pct`, default 25%) flags are added.
- Report a **Licensing & SaaS** section: Marketplace total and share of spend, top publishers and
  offers with owner and change, and the unowned list. Recommend owner tags and license / seat reviews
  with the vendor only — the agent never cancels, changes plans, or edits tags. Seat utilization and
  Microsoft 365 / per-user licensing are out of scope (not in Azure cost data); say so when asked.

### Step 4 — Report

Produce, for the chosen dimension: a **showback table** (owner, monthly $, % of total, resource
count) with the **total** and the **unallocated** row called out explicitly; a **tag inventory**
(every key in use, with cost + resource coverage); a **recommended-coverage** section (which of
`team / env / service / costCenter / app / owner` are present vs missing, with an adopt-the-missing
recommendation); an **untagged-spend** section (total $ + top resources to tag — resources with no
tags at all); and **tag-hygiene** warnings. When inheritance is used, call out the
"allocated via inheritance" amount; when a shared split is used, show direct, shared, and
fully-loaded columns plus any undistributed amount. When `marketplace_spend` ran, add the
**Licensing & SaaS** section and list unowned Marketplace spend with the untagged spend. Recommend tagging actions only — never modify tags. If
cost was partial (Step 1 truncation), say so at the top. If everything is allocated and there is no
untagged spend, say so in one line.

### Step 5 — Save the Live Report

After reporting, refresh the shared Live Report `FinOps: Cost Allocation` so the result is visible in Operations Hub. A scheduled task that already has ListReports/SaveReport steps owns this; follow it and do not save twice.

1. Save only when the run covered the full effective managed scope without a user scope override. Otherwise say the shared report was not refreshed and offer to save under a distinct name such as `FinOps: Cost Allocation (<scope>)`. Skip when the user asks not to save.
2. Call ListReports; call GetReport and reuse the exact-name report's `reportId`, or create it if absent.
3. Load `finops-report-renderer`, its SKILL.md, exact `models.py`, and exact `render.py`. With `datetime.now(timezone.utc)`, call `build_cost_allocation_model(allocate_costs_result, ...)` with `partial`, warnings, and scope coverage; do not construct the model or HTML by hand. Add `month_over_month(...)` output under the `month_over_month` key and `marketplace_spend(...)` output under the `marketplace` key when you computed them. Run `write_report(model, "finops-cost-allocation.html")`.
4. SaveReport the static file with `allowedTools: []`, name `FinOps: Cost Allocation`, and the reused `reportId`. Return the saved report id and version. A report-tool failure never suppresses the analysis result.
## Microsoft allocation guidance

Load [microsoft-allocation-guidance.md](microsoft-allocation-guidance.md) with
`read_skill_file(skill_name="finops-cost-allocation", file_path="microsoft-allocation-guidance.md")`
when the user asks how to improve allocation, tagging or chargeback. It covers:

- the allocation strategy: top-down, prototype small, a list of common shared services, and the
  `cm-resource-parent` tag;
- native tag inheritance;
- **cost allocation rules**, whose reassignments do not appear in the UsageDetails data this skill
  reads;
- audit-first Azure Policy tag enforcement, with a read-only Resource Graph compliance check;
- showback before chargeback;
- the FinOps hubs limitation for pay-as-you-go (MOSA) subscriptions.

Source: https://learn.microsoft.com/en-us/cloud-computing/finops/framework/understand/allocation.
Last reviewed: 2026-10-23.

## Data source: UsageDetails today, FOCUS exports at scale

This pack uses the **Consumption UsageDetails** API (read-only GET) today. For large estates —
Enterprise Agreement / Microsoft Customer Agreement billing scopes, many subscriptions, or row
counts where paging UsageDetails is slow or hits 413s — the recommended source is a **Cost Management
export** in the **FOCUS** format ("Cost and usage details (FOCUS)" dataset, EA and MCA; Microsoft's
current schema version is **1.2-preview**, which also keeps a 1.0 / 1.0r2 option) delivered on a
schedule to a storage account. Pass the export rows to `costs_from_rows(rows)` to get the same
`{resourceId: usd}` input (credits, tax, and adjustments are reported separately, never allocated),
parse `Tags` for the `{resourceId: tags}` input, and the module works unchanged.
`marketplace_spend(rows)` reads the same rows directly.

| FOCUS 1.2 column (Microsoft export) | Field this skill expects | Notes |
|------------------|--------------------------|-------|
| `x_EffectiveCostInUsd` | `cost` (UsageDetails `costInUSD`, amortized) | Preferred by `costs_from_rows` so totals stay in USD like UsageDetails |
| `EffectiveCost` | amortized cost in billing currency | Preferred for showback; spreads reservation / savings-plan purchases |
| `BilledCost` / `x_BilledCostInUsd` | actual cost (`metric=ActualCost`) | Matches the invoice |
| `ResourceId` | `resourceId` (key of `costs` / `tags`) | Matched case-insensitively |
| `Tags` | `tags` | JSON object; parse to a dict (`_row_tags` also accepts the brace-less export form) |
| `ServiceName` / `x_SkuMeterCategory` | `meterCategory`-style service grouping | Approximate equivalent, not identical values |
| `ChargePeriodStart` | `date` | Day granularity for daily exports |
| `ChargeCategory` | `chargeType` | `Usage` / `Purchase` are spend; `Credit` / `Tax` / `Adjustment` are kept out of allocation totals (`costs_from_rows` reports them in `excluded_usd`) |
| `ChargeClass` = `Correction` | `chargeType` = `Refund` | Corrections to a prior period; kept in spend and summed in `corrections_usd` |
| `PublisherName`, `x_PublisherCategory` (`Cloud Provider` / `Vendor`), `x_SkuPlanName`, `x_SkuOrderName` | `publisherName`, `publisherType`, `planName`, `productOrderName` | Marketplace detection and grouping for `marketplace_spend` |
| `x_ResourceGroupName`, `SubAccountId` | `resourceGroup`, `subscriptionId` | Use for managed-scope filtering |
| `BillingCurrency` | `billingCurrencyCode` | FOCUS costs are in billing currency (the `x_…InUsd` columns are USD) |

**FOCUS 1.3 / 1.4 (spec published; not yet in Microsoft's export as of the last review).** The
row helpers already accept these names, so a newer export needs no code change:

- `ServiceProviderName` (the seller — in marketplace scenarios the vendor, not the marketplace) and
  `HostProviderName` (who hosts the underlying infrastructure) replace `ProviderName` /
  `PublisherName`, which were deprecated in 1.3 and **removed in 1.4**. `marketplace_spend` prefers
  `ServiceProviderName` and reports `HostProviderName` as `host_provider`; `InvoiceIssuerName` stays
  the invoicing entity (Microsoft for Marketplace purchases) and is not used as the publisher.
- Split-cost allocation columns `AllocatedMethodId`, `AllocatedMethodDetails`, `AllocatedResourceId`,
  `AllocatedResourceName`, `AllocatedTags`: when a data generator has already split a shared charge,
  allocate on `AllocatedResourceId` / `AllocatedTags` instead of re-splitting it with `shared=`.
  (Cost Management's own cost allocation rules show up today as `x_CostAllocationRuleName`.)
- `ContractApplied` (JSON; reformatted in 1.4) links a cost row to a **ContractCommitment** dataset
  (`ContractCommitmentId`, `ContractCommitmentType`, `ContractCommitmentCategory`,
  `ContractCommitmentCost`, `ContractCommitmentQuantity`, `ContractCommitmentUnit`,
  `ContractCommitmentPeriodStart` / `End`, `ContractId`, `ContractPeriodStart` / `End`) — useful for
  MACC-style commitment burn-down, which is outside this skill.
- 1.4 adds `InvoiceDetail` and `BillingPeriod` datasets for invoice reconciliation (chargeback
  reconciliation; outside this skill).

Sources: Microsoft Learn "FOCUS cost and usage details file schema" (version 1.2-preview) and
"Convert Cost Management data to FOCUS"; FOCUS spec `CHANGELOG.md` (v1.3 Dec 2025, v1.4 Jun 2026),
`serviceprovidername.md`, `hostprovidername.md`, and `marketplace_purchases.md` in
github.com/FinOps-Open-Cost-and-Usage-Spec/FOCUS_Spec; https://focus.finops.org. Last reviewed:
2026-12-02. Re-check the Microsoft schema index before relying on a 1.3+ export.

Guidance (not something the current read-only tool set does automatically):

- Creating the export is a one-time admin action in Cost Management (Exports → "Cost and usage (FOCUS)" dataset)
  by someone with export rights; the agent never creates it.
- Reading the export requires **Storage Blob Data Reader** on the container for the agent's managed
  identity, and the runtime must be able to reach the storage endpoint (allowed egress / private
  endpoint, or a read-only SAS supplied by the operator). The current `RunAzCliReadCommands` tool set
  may need that access configured first.
- Keep managed-scope filtering: filter export rows by `ResourceId` / subscription against the
  effective scope exactly as for UsageDetails.
- **Pay-as-you-go (MOSA) caveat:** FinOps hubs v0.2 and later need FOCUS exports, which the hubs
  documentation says are not available for MOSA subscriptions. For those, stay on UsageDetails.
  Source: https://learn.microsoft.com/en-us/cloud-computing/finops/toolkit/hubs/finops-hubs-overview.
  Last reviewed: 2026-10-23.
