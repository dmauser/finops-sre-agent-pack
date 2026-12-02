---
name: finops-kpi-scorecard
description: Run the FinOps practice, read-only. Forecasts month-end and next-month spend with a confidence band, computes unit economics (cost per request/order/user), scores FinOps KPIs (allocation, tag and budget governance, forecast vs budget, commitment coverage/utilization, Effective Savings Rate, realized savings, waste, anomaly impact, unit-cost trend) with a Crawl/Walk/Run indication, and routes every finding to its accountable owner tag. Uses the bundled scorecard.py with the runtime's sandbox Python tool over the results of the other FinOps skills. Use for the monthly FinOps review, the quarterly executive value review, "are we on track for budget", "what is our effective savings rate", "how much of the identified savings did we actually realize", "what is our cost per transaction", "how mature is our FinOps", and "send each team its cleanup list".
---

## When to use this skill

Use it to **quantify business value** and **manage the FinOps practice** (FinOps Framework domains),
on top of what the other skills already found:

- **Forecasting**: "will we land on budget this month?", "what will next month cost?"
- **Unit economics**: cost per 1,000 requests, per order, per active user, per GB processed, and
  whether it is improving while spend grows.
- **KPIs and governance checks**: allocation %, untagged spend, tag hygiene, budget coverage of
  every managed scope, budgets over, forecast vs budget, forecast accuracy, commitment coverage and
  utilization, Effective Savings Rate (ESR), savings realization rate, addressable waste %, anomaly
  impact %, unit-cost change; with pass/warn/fail and a
  maturity indication (crawl/walk/run). Unscored benchmarks are also reported: anomaly count and
  impact, the Azure Advisor Cost score, and identified vs realized monthly savings.
- **Value realized** (FinOps Framework *KPIs and benchmarking*, *Rate optimization*): the ESR —
  how much less you pay than on-demand list price — and a recommendation lifecycle ledger
  (identified → actioned → realized / not realized) that reports savings only once cost actually
  dropped. See "Effective Savings Rate and realized savings" below.
- **Accountability**: one action list per owner/team from waste, rightsizing and anomaly findings.
- **Practice operations**: the next FinOps iteration's focus, assessment cadence, steering
  committee, onboarding, education and chargeback sequencing. See
  [microsoft-finops-practice.md](microsoft-finops-practice.md) and load it with
  `read_skill_file(skill_name="finops-kpi-scorecard", file_path="microsoft-finops-practice.md")`.

It is the analysis layer of the monthly FinOps review scheduled task. It never changes Azure.

## Required access

- **Cost Management Reader** (UsageDetails for the forecast and totals) and **Reader** on the
  managed scopes; the sibling skills list their own access.
- Optional: **Monitoring Reader** on Application Insights resources to read request counts for
  unit economics.
- Read-only `az` (`RunAzCliReadCommands`) and sandbox Python: use `ExecutePythonCode` when
  available, otherwise `RunInTerminal` with `python3`. No POST/write APIs are used.

## Procedure

### Step 0 — Resolve the managed boundary

First load `finops-managed-scope` and follow its `scope.py` procedure to dynamically GET and validate
the current agent `managedResources`. Do this before every FinOps request; do not reuse a prior list.
Use the validated managed scopes, expanded to their descendant subscriptions/resource groups/resources,
as the default and only scheduled boundary. Scheduled runs are fail-closed with no override. For an
interactive resource named outside that boundary, disclose the mismatch and wait for explicit
confirmation in a subsequent user turn before any broader Azure query. Broad RBAC never expands scope.

Pull UsageDetails independently for every effective scope with the canonical transport from
`finops-managed-scope`, run `prepare_usage_details(...)` (do not merge or scope-filter rows in
model reasoning), de-duplicate overlapping line items, and report included scopes, excluded
resources, unattributed cost rows, and any scope/API coverage gaps.

### Step 1 — Gather the inputs (sibling skills)

Run, or reuse from the same conversation turn, the results of:

| Input | Skill / function | Used for |
| --- | --- | --- |
| `allocation` | `finops-cost-allocation` → `allocate_costs(...)` | allocated %, untagged %, tag hygiene, totals |
| `budgets` | `finops-budget-governance` → `evaluate_budgets(...)` | budget coverage, overruns |
| `commitments` | `finops-commitment-advisor` → `analyze_commitments(...)` | coverage %, utilization % |
| `waste` | `finops-waste-finder` → `find_waste(...)` | addressable waste |
| `rightsizing` | `finops-rightsizing-advisor` → `recommend_rightsizing(...)` | addressable waste |
| `anomalies` | `finops-cost-anomaly-detection` → `detect_anomalies(...)` | anomaly impact |
| `rows` | prepared AmortizedCost UsageDetails, trailing **60 days** | forecast |
| `prior_forecast`, `actual_spend` | `prior_forecast_inputs(daily, closed_month, record_text=...)` (see below) | forecast accuracy |
| `advisor_cost_score` | `GET .../providers/Microsoft.Advisor/advisorScore/Cost` (see the practice guide) | benchmark |
| `effective_savings` | `savings.effective_savings_rate(rows)` over the same AmortizedCost rows (see below) | ESR |
| `savings_ledger` | `savings.savings_ledger(previous, findings, ...)` (see below) | savings realization, realized savings |

Every input is optional; a missing input makes its KPI `unknown` rather than failing. Say which
inputs were missing in the report.

Pass raw Azure responses between steps through deterministic files, not ToolOutputs scanning
(see `finops-managed-scope` section 6). Save each one with `usage.save_finops_input` before running
the analysis: Advisor → `tmp/finops-data/advisor.json`, Resource Graph inventory →
`inventory.json`, budgets → `budgets.json`, tags → `tags.json`. UsageDetails pages are rebuilt
with `find_usage_tool_output_chains(..., after_timestamp=run_start, thread_id=<this run's thread id>, request_url_prefix=...)`.

The forecast and month-over-month inputs need earlier months. Request them with the UsageDetails
`startDate`/`endDate` query parameters (`finops-managed-scope` section 5) — a `$filter` on dates is
ignored and returns only the current billing period. If a requested month is still missing, label
the forecast and month-over-month as partial with the requested vs obtained date range.

For **unit economics**, take business volume from the customer (orders, active users, GB processed)
or, for web workloads, from Application Insights request counts in a managed resource group:

```bash
az monitor app-insights metrics show --app <APP_INSIGHTS_NAME> \
  --resource-group <EFFECTIVE_RESOURCE_GROUP> --metrics requests/count \
  --aggregation sum --interval P30D --offset 30D -o json
```

For **AI workloads**, Azure OpenAI and Foundry (`Microsoft.CognitiveServices/accounts`) emit
platform metrics with no extra setup: `TotalCalls` (API calls) and `TotalTokens` (input + output
tokens). Sum them for exactly the cost window, per account in a managed resource group:

```bash
az monitor metrics list --resource <ACCOUNT_RESOURCE_ID> --metric TotalTokens \
  --aggregation Total --interval P1D \
  --start-time <START>T00:00:00Z --end-time <END_EXCLUSIVE>T00:00:00Z -o json
```

Pair the summed units with the cost of those same accounts (`meterCategory` *Cognitive Services* /
*Foundry Models* rows for their resource ids), e.g.
`unit_economics(ai_cost, tokens, unit_name="token", per=1000, previous_cost=..., previous_units=...)`
for cost per 1,000 tokens. Pull the previous month the same way to get the trend; without it the
trend stays `unknown`.

Use the same period and the same scope for cost and units (e.g. the cost of the resource groups
behind that app). Never invent a unit metric; if none is available, leave `unit_costs` out.

### Step 2 — Compute (bundled scorecard.py, in-sandbox)

```
read_skill_file(skill_name="finops-kpi-scorecard", file_path="scorecard.py")
```

```python
from scorecard import (daily_costs, forecast_spend, unit_economics, kpi_scorecard,
                       route_to_owners, prior_forecast_inputs)

daily = daily_costs(prepared["included_rows"])
forecast = forecast_spend(daily,
                          budget_amount=<monthly budget for the scope, if one exists>)
accuracy = prior_forecast_inputs(daily, closed_month, record_text=previous_review_content)
unit = unit_economics(cost_30d, requests_30d, unit_name="request", per=1000,
                      previous_cost=cost_prev_30d, previous_units=requests_prev_30d)
card = kpi_scorecard(allocation=allocation, budgets=budgets, commitments=commitments,
                     waste=waste, rightsizing=rightsizing, anomalies=anomalies,
                     forecast=forecast, unit_costs=unit, managed_scopes=effective_scopes,
                     prior_forecast=accuracy["prior_forecast"],
                     actual_spend=accuracy["actual_spend"],
                     prior_forecast_source=accuracy["source"],
                     advisor_cost_score=advisor_cost_score,
                     period_days=days_of_usage_analyzed)  # anomaly KPI daily-spend denominator
owners = route_to_owners(waste["findings"] + rightsizing, tags=resource_tags, source="optimization")
```

- `forecast_spend` fits a linear trend over the trailing window, adds day-of-week seasonality when
  at least 28 days exist, and drops the newest day as partial (Cost Management lags 1-2 days).
  It returns `month_end_forecast` with an 80% `month_end_low`/`month_end_high` band,
  `next_month_forecast`, `run_rate_30d`, `confidence` and, with a budget, `budget_status`
  (`on_track` / `at_risk` / `forecast_over`).
- `kpi_scorecard` defaults follow common FinOps targets (allocated ≥ 90%, untagged ≤ 5%,
  every managed scope budgeted, commitment utilization ≥ 95%, waste ≤ 5% of spend). Override with
  `targets={"commitment_coverage_pct": {"target": 60}}` when the customer has agreed different
  targets, and say so. The commitment coverage and utilization targets come from FinOps Foundation
  practice; Microsoft's documentation does not publish numeric targets for them.
- `forecast_accuracy_pct` is `|prior_forecast - actual| / actual`. It passes below 12% and warns up
  to 20%, following Microsoft's forecasting guidance (under 12% is optimized, 12–20% acceptable).
  Get the inputs with `prior_forecast_inputs(daily, "<closed YYYY-MM>", record_text=...)`:
  - **Recorded** (preferred): pass the previous `FinOps: Monthly Review` content from GetReport.
    Each review's renderer writes one line,
    `finops-forecast-record:v1 month=<next month> forecast=<USD> as_of=<date>`, with its forecast
    for the following month; `parse_forecast_record` reads it back.
  - **Reconstructed** (fallback): with no record, the forecast is rebuilt by running
    `forecast_spend` on the days before the closed month. Say that it tests the method, not the
    forecast published at the time.
  - Pass `prior_forecast_source=inputs["source"]`; the KPI is `unknown` when neither is available.
- `next_iteration_focus` lists up to 3 capabilities with failing, then warning, KPIs. Present them
  as candidates for the next FinOps iteration (see the practice guide).
- `route_to_owners` checks the `owner`, `team`, `costCenter`, `service`, `app` tags (case-insensitive,
  first match wins). Unrouted findings are themselves a tag-governance action.
  - The same resource reported by several sources (waste + rightsizing) becomes one item with the
    larger amount and both sources, so an owner's total never counts one resource twice.
  - Anomaly rows from `detect_anomalies` carry a one-day `impact_usd`. Their items are marked
    `amount_basis: "daily"` and excluded from `total_usd`, `unrouted_usd` and `routed_pct`, which
    are monthly. Show them as "$X/day".
  - Anomalies on a `resourceGroup` or `meterCategory` dimension have no single resource to tag, so
    they are returned in `scope_level`, not `unrouted`.
- `effective_savings_rate_pct` passes at ≥ 20% and warns from 10%; `savings_realization_pct`
  (realized ÷ estimated savings over closed recommendations) passes at ≥ 80% and warns from 50%.
  Both are FinOps Foundation practice targets, not Microsoft-published numbers; override them with
  `targets=` when the customer agreed others. With a ledger, `benchmarks` also carries
  `realized_savings_monthly_usd` and `identified_savings_monthly_usd`; with an ESR,
  `effective_savings_usd`.
- `waste_pct` counts each resource once: waste findings already reported by rightsizing are
  skipped, matching the Cost Optimization report. Pass the full `find_waste` result (with
  `findings`); a headline-only waste input cannot be de-duplicated.

### Step 2b — Effective Savings Rate and realized savings (bundled savings.py)

```
read_skill_file(skill_name="finops-kpi-scorecard", file_path="savings.py")
```

```python
from savings import (effective_savings_rate, monthly_resource_costs, savings_ledger,
                     ledger_records, parse_savings_ledger)

esr = effective_savings_rate(prepared["included_rows"])
previous = parse_savings_ledger(previous_report_content or "")
ledger = savings_ledger(previous, open_findings, as_of=run_date,
                        resource_costs=monthly_resource_costs(last_30_day_rows, days=30))
records = ledger_records(ledger)  # pass to the report model so the next run can read them back
card = kpi_scorecard(..., effective_savings=esr, savings_ledger=ledger)
```

**ESR** = (on-demand-equivalent cost − actual amortized cost) ÷ on-demand-equivalent cost, over
the period. It is read-only and needs no extra query: the AmortizedCost UsageDetails rows already
carry the list/pay-as-you-go price. Keep these columns when projecting rows:

- actual cost: `costInUSD` / `effectiveCost` (reservation and savings plan usage at its
  amortized, discounted price);
- on-demand equivalent: `paygCostInUSD` (modern schema) or `payGPrice × quantity`; FOCUS exports
  use `ListCost` / `EffectiveCost`;
- `pricingModel` (`Reservation`, `SavingsPlan`, `OnDemand`, `Spot`) and `chargeType`.

Rules: `UnusedReservation` / `UnusedSavingsPlan` rows add to actual cost with no on-demand
equivalent, so unused commitment lowers the ESR (reported as `unused_commitment_usd`). `Purchase`,
`Refund`, tax and rounding rows are excluded (`rows_excluded`) because amortized usage already
spreads purchases. Rows with no list price count as no saving and lower
`list_price_coverage_pct`; below 95% a warning says the ESR is understated. The result splits
`commitment_savings_usd` (reservations and savings plans) from `other_discount_savings_usd`
(negotiated/EA, Spot, Hybrid Benefit-adjusted prices) and gives a `by_month` trend.
`available: false` with a `reason` means no usable usage rows.

**Realized-savings ledger.** Identified savings are a forecast; the ledger tracks each
recommendation by (resourceId, source) across runs:

| Status | Meaning |
| --- | --- |
| `identified` | still recommended this run (baseline cost and first-seen date are kept) |
| `actioned` | no longer recommended, but cost has not dropped yet (within `grace_days`, 30) or no cost data |
| `realized` | cost fell by ≥ half the estimate; the saving claimed is capped at the estimate, and a resource absent from the cost data counts as deleted |
| `not_realized` | closed for longer than `grace_days` without the cost drop |

`realized` and `not_realized` are kept for `retain_days` (365) and reopen as `identified` if the
finding returns. `summary` reports `identified_usd`, `actioned_usd`, `realized_monthly_usd`,
`realized_annualized_usd`, `newly_realized_usd`, `not_realized_usd`, `realization_rate_pct` and
`avg_days_to_action`. Findings without a `resourceId` cannot be tracked and are counted in
`untracked_findings`.

Persist the ledger in the report itself: the executive value report renders one line per entry,
`finops-savings-ledger:v1 key=<url-encoded resourceId> source=... status=... est=... baseline=...
identified=... closed=... realized=...`. The next run calls GetReport on the same report and
`parse_savings_ledger(content)`; agent memory with the same lines works too. On the first run the
ledger starts empty and nothing is realized yet — say so rather than reporting zero savings as a
result.

### Step 3 — Report

1. **Forecast**: month-to-date, month-end forecast with its band, budget status, next month,
   confidence and method. Never present the forecast as a single exact number.
2. **Scorecard**: one table row per KPI (value, target, status), the score and the maturity
   indication, the ordered `actions` list (fail before warn), `benchmarks`, and
   `next_iteration_focus`.
3. **Governance checks**: `governance_checks` (tag policy and budget coverage) with
   `uncovered_budget_scopes` listed by name.
4. **Unit economics**: cost per unit, change vs previous period, and the interpretation. A rising
   total with a falling unit cost is healthy growth.
5. **Owner action lists**: one section per owner with total monthly savings and items; then the
   `unrouted` items as "needs an owner tag"; then `scope_level` anomalies (per day) as
   "resource-group or meter-level, no single owner".

Report the excluded resources, missing inputs and warnings. Recommend only — read-only only.

### Step 4 — Save the Live Report

After reporting, refresh the shared Live Report `FinOps: Monthly Review` so the result is visible in Operations Hub. A scheduled task that already has ListReports/SaveReport steps owns this; follow it and do not save twice.

1. Save only when the run covered the full effective managed scope without a user scope override. Otherwise say the shared report was not refreshed and offer to save under a distinct name such as `FinOps: Monthly Review (<scope>)`. Skip when the user asks not to save.
2. Call ListReports; call GetReport and reuse the exact-name report's `reportId`, or create it if absent.
3. Load `finops-report-renderer`, its SKILL.md, exact `models.py`, and exact `render.py`. With `datetime.now(timezone.utc)`, call `build_monthly_review_model({"month": ..., "scorecard": kpi_scorecard_result, "forecast": ..., "month_over_month": ..., "routing": ..., "unit_economics": ...}, ...)` with `partial`, warnings, and scope coverage; do not construct the model or HTML by hand. Run `write_report(model, "finops-monthly-review.html")`.
4. SaveReport the static file with `allowedTools: []`, name `FinOps: Monthly Review`, and the reused `reportId`. Return the saved report id and version. A report-tool failure never suppresses the analysis result.

### Step 5 — Quarterly executive value review

The `executive-value-report` scheduled task (or a chat request for "the quarterly executive value
report") follows this contract for the calendar quarter that just closed:

1. **Data**: pull AmortizedCost UsageDetails **once** per effective scope for exactly the closed
   quarter with `startDate`/`endDate` (never the current partial quarter), keeping the ESR pricing
   columns (`paygCostInUSD` or `payGPrice` + `quantity`, `pricingModel`, `chargeType`,
   `resourceId`), using the `finops-managed-scope` fast-paging contract and its partial-range
   labelling. Get the prior quarter's total with one read-only Cost Management `query`
   (AmortizedCost, monthly granularity) per scope; omit `previous_usd` when it fails. Every step
   slices this one dataset; do not re-pull.
2. **Findings**: run the `finops-cost-optimization-report` contract (including commitments) and the
   `finops-cost-vs-reliability` contract over the last 30 days of that dataset.
3. **Value**: Step 2b on the quarter's rows (`effective_savings_rate`) and on the open waste,
   rightsizing and commitment findings, reading the previous ledger with
   `parse_savings_ledger(<GetReport content of FinOps: Executive Value>)`, `as_of` = the first day
   after the quarter, and `monthly_resource_costs(<last 30 days>, days=30)`.
4. **Plan**: `evaluate_budgets`; quarter actual vs budget (sum of the monthly amounts) and, per
   month, actual vs budget vs forecast; `unit_economics` quarter vs prior quarter only with a real
   unit metric, plus the per-month cost per unit as `unit_cost_trend`.
5. **Scorecard**: `kpi_scorecard(..., effective_savings=esr, savings_ledger=ledger)` with
   `period_days` = days actually analyzed.
6. **Decisions needed** (at most eight), only from computed results, each with owner and computed
   monthly impact (empty when no helper computed one): commitment purchases with their term and
   lock-in tradeoff, cost-vs-reliability investments or cost-cut flags, budgets forecast over,
   not-realized savings to escalate, and `next_iteration_focus`.
7. **Report**: `build_executive_value_model({"quarter", "scorecard", "spend", "unit_economics",
   "unit_cost_trend", "effective_savings", "savings_ledger", "ledger_records", "decisions"}, ...)`
   from `finops-report-renderer`. Always pass `ledger_records(ledger)`: they are what next
   quarter's run reads back. Save as `FinOps: Executive Value`.
8. **Summary**: spend vs budget and prior quarter, unit-cost trend, ESR with list-price coverage,
   realized vs identified savings (monthly and annualized) and realization rate, decisions with
   owner and impact, maturity and next focus. Label partial inputs. Recommend only.

## Operating the practice with SRE Agent

These patterns turn the scorecard into a running FinOps operating model. They use SRE Agent
features configured by the customer; this skill and `finops-investigator` stay read-only.

- **Monthly FinOps review**: the `monthly-finops-review` scheduled task runs this skill on the 1st of
  each month, saves the `FinOps: Monthly Review` Live Report, and posts the scorecard, forecast,
  month-over-month variance and owner action lists.
- **Quarterly executive value review**: the `executive-value-report` scheduled task runs this
  skill (with `savings.py`) on the 3rd of January, April, July and October for the closed quarter
  and saves the `FinOps: Executive Value` Live Report: spend vs budget and forecast, unit-cost
  trend, ESR, realized savings, decisions needed and maturity posture (FinOps Framework
  *Executive strategy alignment*).
- **Alert-triggered investigations**: send Cost Management anomaly alerts, budget alerts (actual and
  forecast thresholds) and Azure Monitor alerts to an action group that the SRE Agent receives as
  incidents. Create an incident response plan that matches them (for example title contains
  "budget" or "anomaly") and hands them to the `finops-investigator` subagent with the prompt
  "investigate this cost alert: run finops-cost-anomaly-detection for the alert scope and window,
  explain the drivers and route the findings to owners".
- **Owner routing**: deliver each owner's list from `route_to_owners` through the customer's channel
  (email from the scheduled task, Teams, or a ticket per owner via an incident platform connector).
- **IaC remediation**: the fix for waste and rightsizing belongs in the customer's infrastructure
  code, not in a portal click. Connect the IaC repository to SRE Agent as a code source and ask the
  base agent (not `finops-investigator`) to open a pull request with the change, for example "open a
  PR in <repo> that changes the SKU of <resource> to <target> per the rightsizing finding". Owners
  review and merge through their normal change process.
- **Governance follow-up**: for failing tag KPIs, recommend Azure Policy `Require a tag` or
  `Inherit a tag from the resource group` assignments; for uncovered scopes, `finops-budget-editor`
  drafts the budget after explicit confirmation.

## Notes

- Forecasts are statistical, not commitments; with less than 14 days of history confidence is low.
- Exclude credits from a usage forecast with `daily_costs(rows, include_credits=False)` when the
  customer wants the usage trend rather than the invoice.
- Microsoft's forecasting guidance:
  - Exclude one-time purchases (`ChargeType=Purchase`) from the usage trend with
    `daily_costs(rows, exclude_purchases=True)`, and forecast them separately.
  - Use a look-back period at least as long as the forecast horizon. The 60-day default covers the
    month-end and next-month horizons; widen `history_days` for longer horizons.
  - Review forecasts monthly or quarterly.

  Source: https://learn.microsoft.com/en-us/cloud-computing/finops/framework/quantify/forecasting.
  Last reviewed: 2026-10-23.
- Unit economics: cost that cannot be mapped to a unit is shared overhead. Report it as overhead;
  do not spread it silently.
  Source: https://learn.microsoft.com/en-us/cloud-computing/finops/framework/quantify/unit-economics.
  Last reviewed: 2026-10-23.
- KPI values are as good as their inputs: a scorecard built from a partial UsageDetails pull must be
  labeled partial.
