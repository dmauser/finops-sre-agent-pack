---
name: finops-cost-anomaly-detection
description: Detect Azure cost spikes and explain why they happened. Pulls the daily cost time-series from Cost Management (Consumption UsageDetails), detects per-service/per-meter anomalies with the bundled detect.py using the runtime's sandbox Python tool, then correlates each spike to recent deployments, activity-log changes, and GitHub merges to surface a probable cause. Use for scheduled cost monitoring, "did anything spike this week and why", and adding a cost lens to incident investigations.
---

## When to use this skill

Use it when the user wants to **find cost spikes and understand their cause** — daily/weekly
automated cost monitoring, an on-demand "why did cost go up?" question, or a cost check during an
incident. This skill does **detection + root-cause correlation**, not just totals. For a plain
periodic cost summary, use `cost-optimization-report` instead.

## Required access

- **Cost Management Reader** on the subscription (or billing scope) for the agent's managed
  identity. Without it, UsageDetails returns no cost values. This is a one-time RBAC grant (see the
  plugin README). (Enterprise Agreement rows legitimately have no `costInUSD`; their billing-currency
  `cost` is used instead.)
- Read-only `az` (`RunAzCliReadCommands`), the GitHub connector (for change correlation), and
  sandbox Python: use `ExecutePythonCode` when available, otherwise `RunInTerminal` with
  `python3`. No POST/write APIs are used.

## Procedure

### Step 0 — Resolve the managed boundary

First load `finops-managed-scope` and follow its `scope.py` procedure to dynamically GET and validate
the current agent `managedResources`; never reuse cached scope. Managed scopes and expanded descendants
are the default boundary. Scheduled runs are strict/fail-closed and accept no override. An interactive
named resource outside scope requires disclosure and explicit confirmation in a subsequent turn before
any broader query. Broad RBAC never silently expands scope.

Pull UsageDetails independently for every effective scope where supported, paginate each scope
independently, and track completeness per scope. De-duplicate overlap, then filter resource ids and
scope fields against the expanded boundary as defense in depth. Scope deployment and Activity Log
correlation to the same effective scope/resource. Report included scopes, excluded rows, unattributed
cost, unsupported scopes, and partial/failed coverage.

### Step 1 — Pull the daily cost time-series

Use the **modern Consumption UsageDetails GET** (the Cost Management Query/POST aggregation API is
blocked by the read-only gate and is **not needed** — detection happens client-side). Request a
trailing window large enough for a baseline plus the current period (default: 35 days).

**Start with a bounded page size, minimal field projection, and full pagination.** Request the
trailing window directly with the `startDate`/`endDate` query parameters (`YYYY-MM-DD`, inclusive;
`finops-managed-scope` §5) and `%24top=1000`, project only the fields the detector needs with
`--query`, and follow every `nextLink`. Without `startDate`/`endDate` the API returns only the
current billing period, so on the 3rd of a month the baseline would be 2 days. Never put dates in
`%24filter`: it does not support date properties and silently ignores them.

The controls solve different problems:

1. **Bounded `%24top` limits each server page.** A `413 Request Too Large` is a server-side response
   size failure. Start at `%24top=1000`; if the initial request or a `nextLink` returns 413, retry the
   same request with a smaller page size (`100`, then `20`).
2. **`--query` keeps retained data small.** It is applied client-side after download, so it cannot by
   itself prevent a server 413. It does keep the JSON stored, concatenated, and passed to the sandbox
   limited to the fields the analysis uses.
3. **Date slicing is the final fallback.** If bounded pages still fail, split the trailing window into
   short, non-overlapping `startDate`/`endDate` slices, paginate each slice, and de-duplicate the
   combined rows.

```bash
az rest --method get --url "https://management.azure.com/subscriptions/<SUB_ID>/providers/Microsoft.Consumption/usageDetails?api-version=2023-05-01&metric=AmortizedCost&startDate=<START>&endDate=<END>&%24top=1000" \
  --query "{value: value[].{id: id, date: properties.date, cost: properties.costInUSD, costInBillingCurrency: properties.costInBillingCurrency, billingCost: properties.cost, billingCurrencyCode: properties.billingCurrencyCode, billingCurrency: properties.billingCurrency, chargeType: properties.chargeType, meterCategory: properties.meterCategory, subscriptionId: properties.subscriptionId, resourceGroup: properties.resourceGroup, instanceName: properties.instanceName, resourceId: properties.resourceId, tags: tags}, nextLink: nextLink}"
```

- **Primary anti-413 sequence:** bounded `%24top=1000`; on 413 retry with `100`, then `20`. On a
  timeout (exit 124) retry with `500`, then `250`, then calendar-month slices (see `finops-managed-scope`).
- **`--query` projection (retained-payload hygiene):** keeps only `{date, cost, meterCategory,
  resourceGroup, resourceId, tags}` plus `nextLink`, so the concatenated dataset stays small.
- **Paginate the complete result:** follow `nextLink` until absent. `nextLink` already carries the
  skip token — GET it as-is (don't re-add parameters). Note the
  `nextLink` in the raw body is HTML-escaped (`&amp;`) — decode `&amp;`→`&` before following it.
- **Date-slice fallback:** only if smaller pages still 413, retry with short, non-overlapping
  `startDate=<SLICE_START>&endDate=<SLICE_END>` windows. Verify returned dates and de-duplicate the
  concatenated slices with `finops-managed-scope`'s `filter_usage_details(..., sources=...)`
  (one label per slice); never key on `id` or `(resourceId, date, meterId)`, which distinct rows share.
- **Never proceed on silently-partial cost.** If the pull cannot complete after all fallbacks,
  keep the rows you have **but explicitly label every downstream total as "partial — cost pull
  truncated, spend understated"** so the numbers aren't trusted as complete.
- The projected rows already match the shape `detect.py` expects:
  `{date, cost, meterCategory, resourceGroup, resourceId, tags}` — `date` from
  `properties.date`, `cost` from `properties.costInUSD` (normalized by `prepare_usage_details`
  to the billing-currency cost for Enterprise Agreement rows). Use `metric=AmortizedCost` so a
  reservation or savings plan purchase is not flagged as an anomaly. For `resourceId` use
  **`properties.instanceName`** (in modern billing the full ARM resource id lives there and
  `properties.resourceId` is null); fall back to `properties.resourceId` when `instanceName`
  is absent.
- Pass the persisted page envelopes to `finops-managed-scope`'s
  `prepare_usage_details(...)`; call `detect_anomalies` only with its `included_rows`. Do not
  concatenate, de-duplicate, or scope-filter pages in model reasoning.

### Step 2 — Detect (bundled detect.py, in-sandbox)

Read the detector and run it with the available sandbox Python tool:
`ExecutePythonCode`, or `RunInTerminal` with `python3` when that is the runtime-provided tool.

```
read_skill_file(skill_name="finops-cost-anomaly-detection", file_path="detect.py")
```

```python
from detect import detect_anomalies, summarize_credits
anomalies = detect_anomalies(line_items)   # returns list ranked by impact_usd desc
credits = summarize_credits(line_items)    # negative rows (refunds/credits), reported separately
```

`detect_anomalies` handles all detection rules — do **not** re-implement them in the prompt:

- Per-dimension trailing baseline (`meterCategory`, `resourceGroup`, `resourceId`); a spike fires
  when today exceeds `mean + k*std` **or** is ≥ `wow_ratio`× the same day last week, and only when
  the absolute change clears `min_delta_usd` (defaults `k=3`, `wow_ratio=1.5`, `min_delta_usd=$5`).
- Dimensions with no prior history are labelled `new_spend`, not `spike`.
- **Drops** (`detect_drops=True`, default): a dimension with history whose current day falls below
  `mean - k*std` (trigger `baseline_drop`) or to ≤ 1/`wow_ratio` of the same day last week (trigger
  `wow_drop`), with the absolute fall ≥ `min_delta_usd`, is reported as `kind: "drop"`. This
  includes a dimension with steady spend that is **zero** on the latest complete day (resource
  deleted, outage, broken pipeline). Pass `detect_drops=False` for spike-only behaviour.
- Every anomaly carries `direction` (`"up"` for spike/new_spend, `"down"` for drop) and a
  **positive** `impact_usd` (for drops: the fall below baseline / last week), so impact ranking mixes
  both directions correctly. `dod_delta_usd` / `wow_delta_usd` keep their sign (negative for drops).
- `sustained: true` means the 3 most recent complete days (today, −1, −2) all moved by ≥
  `min_delta_usd` versus the baseline mean in the anomaly's direction — a step change rather than a
  one-day blip. Informational only; it does not change detection.
- **Credits / refunds:** negative-cost rows (refunds, credits, reservation refunds) are excluded from
  detection so they cannot mask a spike or fabricate a drop. Always call `summarize_credits(...)`
  alongside and report its `total_credit_usd`, `today_credit_usd`, `by_day`, `by_dimension`,
  `by_charge_type`, and `top_rows` as a separate "credits & refunds" line (amounts are positive
  magnitudes; `top_rows[].cost` keeps the raw negative value).
- **Tags as strings:** `tag:<key>` dimensions accept a tags dict, a JSON object string
  (`'{"env": "prod"}'`), or the bare UsageDetails form (`'"env": "prod","team": "x"'`); key
  matching is case-insensitive and malformed tags are treated as no tags.
- Billing lag: pass `assume_last_partial=True` (default) so the partial newest day is excluded and
  the last **complete** day is analysed. Never flag the partial trailing day.
- Results are ranked by **absolute dollar impact**, not percentage.

Tune via keyword args (`baseline_days`, `k`, `min_delta_usd`, `wow_ratio`) — daily watchers use
tighter settings than weekly ones.

### Step 3 — Correlate each spike to a probable cause

For every returned anomaly, gather evidence in the same date window (spike day ± 1) scoped to the
spiking `value` (resource / RG / meter):

- **Deployments:** `az deployment group list -g <RG>` and `az deployment sub list` — match
  `properties.timestamp` near the spike.
- **Activity log:** `az monitor activity-log list --start-time <T-1d> --end-time <T+1d>` — write
  and action operations on the resource/RG (scale, SKU change, create).
- **GitHub changes:** via the connector, `List Commits` / `List Pull Requests` (merged) near the
  spike date for the connected repo(s).

Join on **resource/RG identity + timestamp proximity**. Present matches as **candidate causes with
evidence links** — correlation, not proof. If nothing correlates, say so ("no deployment/change
found near this spike") rather than inventing a cause.

Interpreting the new signals:

- **Drop (`direction: "down"`)** can be a **savings win** (rightsizing, shutdown schedule,
  decommission) or an **outage / broken pipeline** (resource deleted, crashed, scaled to zero, data
  not flowing). Cross-check **Resource Health** (read-only `az rest` GET of
  `<resourceId>/providers/Microsoft.ResourceHealth/availabilityStatuses/current`), whether the
  resource still exists, and the activity log for delete/stop/scale-in operations before calling it
  a saving. A drop to `current_usd: 0` with no matching change is an availability question first.
- **Sustained spike (`sustained: true`)** usually means a **scale-out, SKU change, or new workload**
  rather than a one-off — check deployments and activity-log scale/SKU writes around the first
  elevated day (today − 2). A non-sustained spike is more likely a burst, batch job, or retry storm.
- **Credits** from `summarize_credits` are not anomalies; mention them so a net-cost view that
  includes refunds does not look like a drop.
- **Resource changes (who changed what):** Azure Resource Graph keeps the last 14 days of resource
  changes. Microsoft recommends it for finding the cause of unexpected charges:

  ```bash
  az graph query --subscriptions <EFFECTIVE_SUBSCRIPTION_ID> -o json -q "resourcechanges
  | extend t = todatetime(properties.changeAttributes.timestamp), rid = tostring(properties.targetResourceId)
  | where t between (datetime(<T-1d>) .. datetime(<T+1d>)) and rid startswith '<SCOPE_ID_LOWER>'
  | project t, rid, changeType = tostring(properties.changeType),
            changedBy = tostring(properties.changeAttributes.changedBy), changes = properties.changes
  | order by t desc"
  ```

  Source: https://learn.microsoft.com/en-us/azure/cost-management-billing/understand/analyze-unexpected-charges.
  Last reviewed: 2026-10-23.

### Step 4 — Report

Emit a ranked list; each row: `{value, current_usd, dod_delta_usd, dod_delta_pct, wow_delta_usd,
date, kind, direction, sustained, candidate cause(s) with links}`, plus a one-line executive
summary and, when `summarize_credits` found any, a separate credits/refunds line. In scheduled mode,
**report only when `detect_anomalies` returns a non-empty list**; otherwise emit a short "no
anomalies" line.

### Step 4b — Track the anomaly lifecycle

The FinOps Framework *Anomaly management* capability runs detection → notification → analysis
(root cause) → resolution. Detection is one day at a time; the bundled `lifecycle.py` joins it with
the records from earlier runs so an anomaly keeps one id until it is resolved. It is pure and
read-only: it does no Azure calls and no I/O.

```
read_skill_file(skill_name="finops-cost-anomaly-detection", file_path="lifecycle.py")
```

```python
from lifecycle import track_lifecycle
lc = track_lifecycle(anomalies, prior_records, scope=<effective scope id>,
                     today=<analyzed date>, now=datetime.now(timezone.utc))
# lc = {"date", "scope", "records", "anomalies", "summary"}
```

- **State lives in agent memory, not Azure.** Load `prior_records` from the agent's memory, for
  example a knowledge file `memories/synthesizedKnowledge/finops-anomaly-lifecycle.json`, and
  after the run save `lc["records"]` back to the same place. Pass all records; records from other
  scopes pass through unchanged. Run it once per effective scope, feeding each run's `records`
  into the next. If no prior records exist, pass `[]` and say that the lifecycle history starts
  with this run (every anomaly is `new`). Never invent timestamps.
- **Identity.** A signal is `scope | dimension | value | direction` (case-insensitive). Direction
  is used instead of `kind` because `new_spend` becomes `spike` once it has history. The episode
  id is `anom-` + 12 hex characters of SHA-256 over the signal plus `started_on`, which is the
  detection date, or 2 days earlier when `sustained`. `lc["anomalies"]` is the detection list with
  `anomaly_id` and `lifecycle_status` added; pass it to the report instead of the raw list.
- **Status:**

  | Status | Meaning | `next_action` |
  |--------|---------|---------------|
  | `new` | First detection of this signal | `notify` |
  | `recurring` | Fires again within 30 days (`recurrence_window_days`) of a resolution; new id with `recurrence_of` | `notify` |
  | `open` | Seen before, nobody has acknowledged it | `acknowledge`, or `escalate` after `ack_sla_hours` (24) |
  | `acknowledged` | `acknowledged_at` is set | `find_root_cause` |
  | `root_caused` | `root_cause` or `root_caused_at` is set | `resolve` |
  | `resolved` | `resolved_at` set by a person (`resolution: "manual"`), or not detected for `clear_after_days` (3) days (`resolution: "cleared"`, `resolved_at` = the day after it was last seen) | `close_incident` / `confirm_resolution` in the run that cleared it |

  Re-running the same analyzed day is idempotent: `days_detected` and `cumulative_impact_usd`
  only advance on a later day.
- **Per-record fields:** `id, scope, dimension, value, direction, kind, status, active` (detected
  this run)`, started_on, first_seen, last_seen, detected_at, acknowledged_at, root_cause,
  root_caused_at, resolved_at, resolution, incident_id, thread_id, recurrence_of,
  recurrence_count, days_detected, current_usd, latest_impact_usd, peak_impact_usd,
  cumulative_impact_usd, age_days, days_since_last_seen, time_to_detect_hours,
  time_to_acknowledge_hours, time_to_root_cause_hours, time_to_resolve_hours, resolved_this_run,
  next_action`. Durations are measured from `detected_at` (detect: from `started_on` 00:00 UTC).
- **`summary` KPIs:** `status_counts`, `active_count`, `unresolved_count`,
  `unresolved_increase_count`, `unresolved_impact_usd`, `new_this_run`, `resolved_this_run`,
  `cleared_count`, `recurring_count`, `oldest_unresolved_age_days`, `mean_time_to_detect_hours`,
  `mean_time_to_acknowledge_hours`, `mean_time_to_resolve_hours` (manual resolutions only),
  `pct_acknowledged`, `pct_with_root_cause`. `unresolved_impact_usd` counts only increases and,
  like `finops-kpi-scorecard`'s `anomaly_impact_pct`, sums within each dimension and keeps the
  largest, because the same spike is reported on the meter, resource group, and resource. Counts
  are per record, so one spike can count once per dimension.
- **Linking to SRE Agent incidents and threads.** Record the link on the record; the skill never
  creates or changes Azure resources:
  - when the anomaly arrived as an incident (a Cost Management anomaly alert routed through an
    action group and an incident response plan), set `incident_id` to that incident;
  - otherwise set `thread_id` to the scheduled-task or chat thread that reported it, and reuse that
    thread for follow-ups instead of opening a new one;
  - when a person acknowledges it in the thread or incident, set `acknowledged_at`; when a person
    confirms a cause (for example one of the Step 3 candidates), set `root_cause` and
    `root_caused_at`; when the incident is closed or a person marks it fixed or expected, set
    `resolved_at`. Use the time of that event, not the run time.
  - `next_action: "escalate"` means nobody acknowledged it within the SLA; mention it again in the
    report. `close_incident` means the signal cleared while an incident is still linked; suggest
    closing it rather than closing it yourself.

### Step 5 — Save the Live Report

After reporting, refresh the shared Live Report `FinOps: Cost Anomalies` so the result is visible in Operations Hub. A scheduled task that already has ListReports/SaveReport steps owns this; follow it and do not save twice.

1. Save only when the run covered the full effective managed scope without a user scope override. Otherwise say the shared report was not refreshed and offer to save under a distinct name such as `FinOps: Cost Anomalies (<scope>)`. Skip when the user asks not to save.
2. Call ListReports; call GetReport and reuse the exact-name report's `reportId`, or create it if absent.
3. Load `finops-report-renderer`, its SKILL.md, exact `models.py`, and exact `render.py`. With `datetime.now(timezone.utc)`, call `build_cost_anomaly_model({"date", "anomalies", "credits", "daily"}, ...)` with `partial`, warnings, and scope coverage; do not construct the model or HTML by hand. Pass the analyzed date, the anomalies with their `cause` or `candidate_causes`, `summarize_credits` output, and daily usage totals as `[{"date", "cost_usd"}]`. Save it even when no anomalies were found. Run `write_report(model, "finops-cost-anomalies.html")`.
4. SaveReport the static file with `allowedTools: []`, name `FinOps: Cost Anomalies`, and the reused `reportId`. Return the saved report id and version. A report-tool failure never suppresses the analysis result.
## Microsoft anomaly management guidance

This skill complements Microsoft's native anomaly detection; it does not replace it.

- **Native anomaly alerts.** Cost Management detects anomalies for each subscription with a
  WaveNet-based model trained on the last 60 days of usage. It evaluates about 36 hours after the
  end of each UTC day. Microsoft recommends subscribing to anomaly alerts on every subscription.
  Check what exists with a read-only GET for each effective subscription:

  ```bash
  az rest --method get --url "https://management.azure.com/subscriptions/<SUB>/providers/Microsoft.CostManagement/scheduledActions?api-version=2023-11-01" \
    --query "value[?kind=='InsightAlert'].{name:name, status:properties.status, to:properties.notification.to}" -o json
  ```

  If a subscription has no `InsightAlert`, recommend creating one in Cost Analysis → Alerts, or
  with the scheduled actions API. Creating one needs Cost Management Contributor; the agent does
  not create it. Native anomaly alerts are not available in Azure Government.
- **Change types.** Microsoft classifies a cost change as **new** (a cost that did not exist before),
  **removed** (a cost that stopped), or **changed** (a cost that went up or down). This skill maps
  to them as follows:
  - `kind: new_spend` → new
  - a drop to zero → removed
  - other spikes and drops → changed
- **KPIs** to track over time, in the Monthly Review: number of anomalies, their cost impact, time
  to detect, time to resolve, and false positives. `finops-kpi-scorecard` reports the anomaly count
  and impact under `benchmarks`, and scores `anomaly_impact_pct`. `lifecycle.py` (Step 4b) adds
  time to detect, acknowledge, and resolve, % with root cause, and unresolved anomaly cost.
- Combine automated detection with a periodic manual review of cost trends. The weekly and monthly
  Live Reports provide that review.

Sources: https://learn.microsoft.com/en-us/cloud-computing/finops/framework/understand/anomalies ·
https://learn.microsoft.com/en-us/azure/cost-management-billing/understand/analyze-unexpected-charges
Last reviewed: 2026-10-23

## Delivery modes

- **Scheduled task (primary):** run daily/weekly; post the report only on a threshold crossing.
- **Interactive:** the installed `finops-investigator` agent calls this skill for "did anything spike and
  why?" drill-downs.
- **Incident-time:** invoked during a reliability investigation to check whether an incident had a
  cost signature.

## Known limits

| Limit | Behavior |
|-------|----------|
| Billing lag (1-2 days) | `assume_last_partial=True` excludes the partial newest day |
| Microsoft Fabric cost | Not in the Consumption surface — out of scope; state it explicitly |
| Weak tag coverage | Where tags are missing, correlate on resource/RG identity instead of team/owner |
| Correlation != causation | Present candidate causes with evidence; do not claim certainty |
| Step change absorbed by the baseline | A sustained increase can stop being flagged and be auto-`cleared` while cost stays high; check `current_usd` before confirming a `cleared` resolution |
| Lifecycle history | Only as good as the records saved in agent memory; with no prior records every anomaly is `new` |
| Cost Management Reader missing | `prepare_usage_details` reports `missing_cost_count` for rows with no cost at all — stop and report the missing grant, don't guess (a null `costInUSD` on EA rows is expected, not missing access) |

## Testing

`detect.py` is pure and offline-testable. Run `pytest tests/` at the repo root — see
`tests/test_detect.py` for the Layer-1 suite (known spike, tiny-meter floor, new-spend labelling,
flat-history no-false-alarm, week-over-week creep, dollar-impact ranking, partial-last-day
handling, drops incl. drop-to-zero, credits/refunds isolation and `summarize_credits`, tag-string
parsing, and the `sustained` flag) and the `lifecycle.py` tests (stable ids, idempotent re-runs,
acknowledge/root cause/resolve, auto-clear, recurrence, and dimension de-duplication).
