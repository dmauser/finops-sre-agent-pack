---
name: finops-report-renderer
description: Deterministically renders static FinOps Live Report HTML from structured analysis results. Produces CSP-compliant, nonce-safe, escaped HTML with optional Chart.js visualization, metrics, warnings, and tables; it performs no Azure or connector calls.
---

## Purpose

Use this utility after a FinOps analysis helper has produced structured results. Build a report
model with the matching adapter in `models.py`, call `render_report` or `write_report` from
`render.py`, then pass the output path to `SaveReport` with `allowedTools: []`.

The renderer owns HTML escaping, CSP, nonce placement, Chart.js SRI, empty states, partial-data
warnings, and stable layout. Do not ask the model to regenerate or rewrite the returned HTML.
Adapters do no I/O, make no clock or network calls, and do not mutate their input. Supply
`refreshed_at` explicitly.

Every saved report is a **static snapshot**; nothing re-runs it when someone opens the dashboard.
It only refreshes when a scheduled task (or a user) runs the analysis again and saves a new version.
When a user asks for a report from chat, say so and point them to the pack's scheduled tasks
(installed by `install-api.sh`) to keep it current.

## Adapter API

Load the exact `models.py` and `render.py` files into the same sandbox. Each adapter consumes an
existing deterministic analysis result and returns the generic model accepted by `render_report`
and `write_report`:

```python
from models import (
    build_ai_spend_model,
    build_budget_status_model,
    build_commitment_model,
    build_cost_allocation_model,
    build_cost_anomaly_model,
    build_cost_optimization_model,
    build_cost_overview_model,
    build_cost_vs_reliability_model,
    build_executive_value_model,
    build_monthly_review_model,
    build_rightsizing_savings_model,
    build_sre_agent_spend_model,
    build_waste_model,
)
from render import write_report

model = build_budget_status_model(
    evaluate_budgets_result,
    refreshed_at="2026-08-07T01:30:00Z",
    scope_summary=["/subscriptions/.../resourceGroups/managed"],
    partial=cost_or_scope_pull_was_partial,
    warnings=["One managed scope failed after retries."],
    scope_coverage=[{
        "scope": "/subscriptions/.../resourceGroups/managed",
        "status": "partial",
        "included": 42,
        "excluded": 3,
        "unattributed": 1,
        "cost_usd": 123.45,
        "partial": True,
        "detail": "UsageDetails pagination stopped early.",
    }],
)
path = write_report(model, "finops-budget-status.html")
```

All thirteen functions have the same keyword-only context arguments:

```text
(*, refreshed_at, scope_summary=None, partial=False,
    warnings=None, scope_coverage=None)
```

- `refreshed_at` is required and must be supplied by the caller; adapters never read the clock.
- `scope_summary`, `warnings`, and `scope_coverage` are sorted and de-duplicated deterministically.
- Input-level `partial`, `warnings`, `scope_summary`, and `scope_coverage` fields are also preserved
  when present. Any partial coverage row makes the report partial.
- Scope coverage rows accept the fields shown above. Counts must be integers and monetary values
  must be finite numbers, not numeric strings. `cost_usd` is the included cost in USD, never a
  percentage. A `filter_usage_details` result row can be passed with `scope` and `status` added:
  its `*_count`, `included_cost_usd`, and `attribution_coverage_pct` fields are read directly,
  and the percentage renders in its own Attribution column.
- Text is retained verbatim in the model. Escaping happens only in `render_report`.
- Cost formatting and cost summation use decimal arithmetic at currency boundaries. Invalid,
  non-finite, boolean, or string-encoded numbers are rejected instead of broadly coerced.

### Report-specific inputs

| Adapter | Deterministic helper output |
|---|---|
| `build_cost_overview_model(overview, ...)` | A cost aggregation with `total_usd`, `daily` (`date`, `cost_usd`), `by_service` (`service`, `cost_usd`), and `by_resource_group` (`resource_group`, `cost_usd`). The aliases `daily_totals`, `top_services`, and `top_resource_groups` are accepted. |
| `build_rightsizing_savings_model(result, ...)` | The list returned by `recommend_rightsizing`, or an object containing it as `findings`/`recommendations`. |
| `build_budget_status_model(result, ...)` | The object returned by `evaluate_budgets`. |
| `build_cost_optimization_model(result, ...)` | The object returned by `summarize_optimization`. When it carries `sre_agents`, an SRE Agent spend metric plus "SRE Agent spend" and "SRE Agent findings" sections are added. |
| `build_ai_spend_model(result, ...)` | The object returned by `attribute_ai_costs`. |
| `build_sre_agent_spend_model(result, ...)` | The object returned by `analyze_sre_agent_costs`. |
| `build_cost_vs_reliability_model(result, ...)` | The object returned by `analyze_cost_vs_reliability`. |
| `build_monthly_review_model(review, ...)` | `{"month", "scorecard", "forecast", "month_over_month", "routing", "unit_economics", "sre_agents"}` holding `kpi_scorecard`, `forecast_spend`, `month_over_month`, `route_to_owners`, `unit_economics`, and `analyze_sre_agent_costs` outputs. Only `scorecard` is required; missing inputs become warnings. |
| `build_cost_anomaly_model(result, ...)` | The list returned by `detect_anomalies`, or `{"date", "anomalies", "credits", "daily"}` where `credits` is `summarize_credits` output and `daily` is `[{date, cost_usd}]` for the trend chart. Anomalies may carry optional `cause` or `candidate_causes`. |
| `build_cost_allocation_model(result, ...)` | The object returned by `allocate_costs`, optionally with `month_over_month` set to the `month_over_month` output and `period` set to the analyzed date range text. Unallocated and undistributed shared cost stay visible as their own rows. |
| `build_executive_value_model(value, ...)` | `{"quarter", "scorecard", "spend", "unit_economics", "unit_cost_trend", "effective_savings", "savings_ledger", "ledger_records", "decisions"}` holding `kpi_scorecard`, spend vs plan (`actual_usd`, `budget_usd`, `forecast_usd`, `previous_usd`, `by_month` of `{month, actual_usd, budget_usd, forecast_usd}`), `unit_economics` (one or a list), `[{period, unit, cost_per_unit}]`, `effective_savings_rate`, `savings_ledger`, `ledger_records(...)` lines, and `[{decision, owner, impact_usd, tradeoff, due, status}]` (finops-kpi-scorecard `scorecard.py`/`savings.py`). Every key except `quarter` is optional; missing inputs become warnings. The ledger record lines are rendered verbatim so the next quarter's run can read them back with `parse_savings_ledger`; a line without the `finops-savings-ledger:v1 ` prefix raises `ValueError`. |
| `build_waste_model(result, ...)` | The object returned by `find_waste`. |
| `build_commitment_model(result, ...)` | The object returned by `analyze_commitments`. Pass `inventory_unavailable` to the helper on a 403 so the report shows "unknown" and is marked partial instead of "no commitments". |

The adapters deterministically compute display metrics, charts, and tables from those structured
outputs. They apply explicit stable tie-breakers, retain unknown/empty values, label unvalidated
recommendations and estimates, and never use an LLM to aggregate or construct HTML.

## Model

```python
model = {
    "title": "FinOps: Cost Overview",
    "description": "Daily Azure cost snapshot.",
    "refreshedAt": "2026-08-07T01:30:00Z",
    "scopeSummary": ["/subscriptions/.../resourceGroups/managed"],
    "partial": False,
    "warnings": [],
    "metrics": [
        {"label": "30-day spend", "value": "$123.45", "detail": "AmortizedCost"},
        # Optional KPI presentation fields:
        # "spark": [11.2, 12.9, 12.3, 14.8],  # >= 2 finite numbers; static inline SVG trend
        # "delta": "+8.4% vs prior 30 days",  # short change chip under the value
        # "deltaTone": "warning",             # neutral, good, warning, or critical
    ],
    "chart": {
        "type": "line",
        "label": "Daily cost",
        "title": "Daily cost trend",  # optional section heading; defaults to label
        "labels": ["Aug 1", "Aug 2"],
        "values": [12.3, 14.8],
        # Optional presentation fields (presentation only; never change values):
        # "tones": [None, "critical"],      # per value: null, neutral, good, warning, critical
        # "valueFormat": "currency",        # currency, percent, or number; inferred from label
        # "orientation": "horizontal",      # vertical or horizontal; bars auto-switch to
        #                                   # horizontal with > 8 labels or a label > 14 chars
        # "referenceValue": 100,            # draws a dashed reference line, e.g. a budget limit
        # "referenceLabel": "Budget limit (100%)",
        # "layout": "half",                 # full (default) or half; two consecutive half
        #                                   # cards share a row, a lone half spans the row
        # "description": "Why this chart matters.",
        # "showValues": True,               # print values on bars (default for horizontal bars)
        # "series": [                       # bar/line only; replaces values with named series
        #     {"label": "Covered", "values": [5, 7], "tone": "good"},
        #     {"label": "On-demand", "values": [3, 1], "tone": "warning"},
        # ],
        # "stacked": True,                  # stack the series
        # "centerLabel": "Unallocated",     # doughnut only: text in the hole
        # "centerValue": "12.4%",
    },
    # Optional extra visuals rendered after the primary chart, each validated like "chart"
    # (default layout half): "charts": [{"type": "doughnut", ...}],
    "sections": [
        {
            "title": "Top services",
            "description": "Ranked by cost.",
            "columns": ["Service", "Cost"],
            "rows": [["Storage", "$80.00"]],
            "emptyMessage": "No service cost rows.",
            # Optional presentation fields:
            # "layout": "half",            # full (default) or half, paired like charts
            # "barColumn": "Cost",         # in-cell data bar scaled to the column peak; the
            #                              # value text is always shown beside the bar
            # "totals": ["Total", "$80.00"],  # footer row; must match columns in length
        }
    ],
}
```

All displayed values must already be computed by deterministic analysis code. The renderer does not
derive FinOps totals or recommendations.

Invalid optional chart fields raise `ValueError`: `tones` must match `values` in length, `valueFormat`
and `orientation` must use the listed values, and `referenceValue` must be a number. Every
`series` must match `labels` in length and use a valid tone, doughnuts reject `series`, `layout`
must be `full` or `half`, a `barColumn` must name a column, `totals` must match the columns, and a
metric `spark` must hold at least two finite numbers.

## Presentation

Every report uses the same Azure executive layout. Presentation never changes a value, row, or warning:

1. **Header**: report title, description, last-refreshed time, scope, and status chips (Complete or
   Partial data, the number of metrics needing action or to watch, and the number of data notes).
2. **Partial-data banner**: shown only when `partial` is true, above the metrics.
3. **Metrics**: KPI cards; a `tone` adds a colored accent and a Good/Watch/Action label, `delta`
   adds a change chip, and `spark` adds a static trend line. Bands of up to five cards share one
   row; larger bands split into balanced rows (8 -> 4 + 4, 7 -> 4 + 3) instead of leaving orphans.
4. **Charts**: the primary chart, then any `charts`; tones color individual bars or doughnut slices;
   a reference line marks thresholds such as 100% of budget; doughnuts list each value and its share
   beside the ring. Half-width charts and sections form a two-column dashboard grid.
5. **Data quality and methodology notes**: every warning, in a collapsible panel whose summary shows
   the count.
6. **Sections**: tables. Whole-cell status values (for example `validated`, `fail`, `over`) render as
   badges with their original text; snake_case values are humanized with the original kept as a
   tooltip; Azure resource IDs show the resource name with the full ID expandable. Tables with more
   than 20 rows show the first 15 and keep the rest under "Show N more rows". A `barColumn` adds a
   compact data bar beside each numeric value, and `totals` adds a footer row.
7. **Footer**: managed scope and provenance, stating that the page is a static snapshot that refreshes
   only when its scheduled task runs.

Color is never the only signal: tones also carry text labels, values, or shares. Text colors meet
WCAG AA contrast, half-width cards stack below 860 px, and the KPI band uses two columns below 640 px. CSP, nonce
placement, and Chart.js SRI are unchanged.

## Rendering API

- `render_report(model) -> str`: validate the generic model and return deterministic static HTML.
- `write_report(model, output_path) -> str`: render UTF-8 HTML, create parent directories, and
  return the written path.

Keep `allowedTools: []` when saving the generated static report. Do not add connector calls or
view-time JavaScript data fetching.
