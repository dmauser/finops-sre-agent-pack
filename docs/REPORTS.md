# How to read the FinOps reports

This guide explains, in plain language, what each FinOps Live Report tells you, how its key numbers
are calculated, and what to do with them. Most reports show simple cost totals. A few compute a score
or apply a threshold; for those, the exact rules are listed so you can explain them to your team.

All reports are **read-only and advisory**. They recommend actions; they never change your resources.
Each report also shows a data-quality panel and a refresh time, so you can tell how complete and how
current the data is.

## Reading the layout

Every report follows the same layout, top to bottom:

- **Header**: the last-refreshed time, the scope, and status chips. **Complete data** or **Partial
  data** tells you whether every source answered; **N needs action** and **N to watch** count the
  headline metrics marked Action or Watch; **N data notes** counts the caveats listed further down.
- **Partial-data banner**: appears only when some data couldn't be read. Treat the figures as a lower
  bound until the next refresh.
- **Headline metrics**: cards marked **Good** (green), **Watch** (amber), or **Action** (red).
- **Chart**: red bars cross a limit; a dashed line marks a threshold, such as 100% of budget.
- **Data quality and methodology notes**: expand this panel before acting on the figures. It lists
  every caveat, for example billing lag or unvalidated estimates.
- **Tables**: status values show as colored badges. Azure resource IDs show the resource name; expand
  them for the full ID. Long tables show 15 rows; select **Show N more rows** for the rest.

## Contents

- [Reading the layout](#reading-the-layout)
- [Cost Overview](#cost-overview)
- [Cost Anomalies](#cost-anomalies)
- [Budget Status](#budget-status)
- [Rightsizing Savings](#rightsizing-savings)
- [Cost Allocation](#cost-allocation)
- [Waste Cleanup](#waste-cleanup)
- [Cost Optimization](#cost-optimization)
- [Commitments](#commitments)
- [AI Spend](#ai-spend)
- [SRE Agent Spend](#sre-agent-spend)
- [Cost vs Reliability](#cost-vs-reliability)
- [Monthly Review](#monthly-review)
- [Executive Value](#executive-value)
- [References](#references)

## Cost Overview

**Question it answers:** Where is our money going?

Shows total spend for the period, the daily trend, and the top services and resource groups. These
are straight totals from Azure Cost Management; nothing is estimated.

**Why it matters:** you can't optimize what you can't see. This is the shared starting point for
engineering and finance.

## Cost Anomalies

**Question it answers:** Did anything cost more (or less) than expected yesterday?

For each service, resource group, and resource, the report compares the latest day to its history.

| Finding | Rule |
|---|---|
| **Spike** | The day is above the 28-day average plus 3 standard deviations, **or** at least 1.5× the same day last week, **and** the increase is at least $5 |
| **New spend** | Cost appears on something that had no cost history |
| **Drop** | The same rules in the other direction (below average minus 3 standard deviations, or 1.5× lower than last week, by at least $5) |
| **Sustained** | The last 3 days all moved by at least $5 in the same direction, so it looks like a step change (scale-out, new SKU, new workload) rather than a one-day burst |
| **Credits and refunds** | Negative cost rows, shown separately so they don't look like drops |

Results are ranked by **dollar impact**, not percentage, so a small resource doubling doesn't outrank
a large one growing 20%.

**Anomaly lifecycle** (shown once tracking is in agent memory): each anomaly keeps a stable ID across
runs and moves through **new → open → acknowledged → root caused → resolved** (or **recurring** if it
returns). The report shows unresolved count and impact, mean time to acknowledge and to resolve, the
share with a root cause, and the linked SRE Agent incident where one exists.

**Why it matters:** catching a spike the next day, instead of on the monthly invoice, limits how much
it costs.

## Budget Status

**Question it answers:** Are we going to stay within budget?

Reads your Azure budgets and projects month-end spend (Azure's forecast when available, otherwise
the current run rate). Each budget gets one status:

| Status | Rule |
|---|---|
| **Over budget** | Spend has already reached the budget amount |
| **Forecast over** | Projected month-end spend reaches the budget amount |
| **At risk** | 80% or more of the budget is used, or one of the budget's own "actual" alert thresholds was crossed |
| **Unknown** | The budget has no readable amount, so it cannot be judged. It is never shown as on track |
| **On track** | None of the above |

The run-rate projection counts only complete days: cost data lags, so today is left out.

The portfolio total counts the same spend once. A budget inside another budget (a narrower scope,
or a filtered or duplicate budget on the same scope) is listed but not added, and a monthly amount
is never added to a quarterly or annual one.

**Gated budgets** are the ones over or forecast over. They need a human decision before more is spent.

**Why it matters:** budgets only help if someone acts before the money is gone.

## Rightsizing Savings

**Question it answers:** What can we downsize or turn off?

Combines Azure Advisor recommendations with real utilization and real cost.

| Term | Meaning |
|---|---|
| **Idle** | VM p95 CPU below 5% over at least 7 days of metrics |
| **Oversized** | VM p95 CPU below 20% over at least 7 days of metrics |
| **Validated** | Real utilization or inventory data backs the recommendation |
| **Verify first** | Not enough data to confirm; check with the owner before acting |
| **Estimated monthly savings** | The full cost for idle resources; otherwise Advisor's estimate when available, or about 50% of current cost for a one-size-down change. Never more than the resource costs today. A recommendation that measured utilization contradicts shows no savings |

Items below $5 a month in savings are left out.

**Why it matters:** rightsizing is one of the fastest savings, but cutting the wrong resource causes
incidents. The validated / verify-first split tells you which ones are safe to move on.

## Cost Allocation

**Question it answers:** Which team owns this spend?

Groups cost by the best-populated ownership tag (for example `team`, `owner`, or `costCenter`).

| Term | Meaning |
|---|---|
| **Allocated** | Cost with an owner tag value |
| **Unallocated** | Cost with no owner tag; this is the tagging backlog |
| **Via tag inheritance** | Cost where the tag came from the resource group or subscription, matching Azure Cost Management tag inheritance (a resource's own tag always wins) |
| **Fully loaded cost** | A team's direct cost plus its share of shared costs, when a split rule is supplied |
| **Tag hygiene** | One owner spelled several ways (for example `Payments` and `payments`), which splits their spend |
| **Licensing & SaaS** | Azure Marketplace spend by publisher, offer, and plan, with owner and month-over-month change. Flags unowned offers, new offers, and fast growth |

**Why it matters:** accountability. Teams act on cost they can see is theirs (showback first, then
chargeback).

## Waste Cleanup

**Question it answers:** What are we paying for that nobody uses?

| Type | Examples |
|---|---|
| **Orphan** | Public IPs not attached to anything, NAT gateways with no subnets, private endpoints whose connections are all disconnected or rejected |
| **Idle** | Standard load balancers or application gateways with empty backends, VPN or ExpressRoute gateways with no connections |
| **Stale** | Snapshots older than 90 days |

Savings are the resource's full current monthly cost. **Hygiene** items (detached NICs) and **review**
items (Log Analytics workspaces that may need a commitment tier or a retention review) carry no
claimed saving. Idle VMs, unattached disks, and empty App Service plans are covered by
[Rightsizing Savings](#rightsizing-savings), so nothing is counted twice.

**Storage tier and lifecycle review** lists storage accounts that keep rarely read data on Hot,
have no lifecycle management policy, use geo-redundancy outside production, or keep large noncurrent
versions. Tiering savings are net of access and early-deletion charges, use the prices you supply,
and are review items, so they are not added to the savings total.

**Why it matters:** waste is pure cost with no value, and it's usually the easiest money to recover.

## Cost Optimization

**Question it answers:** What should we do first?

An executive rollup of the other reports with one prioritized action list. Different savings types
(rightsizing, waste, commitments) are shown **separately and are not added together**, because some
overlap. For example, deleting a VM and buying a reservation for it can't both be counted.

**Why it matters:** one prioritized list makes it easy to decide and assign work.

## Commitments

**Question it answers:** Should we buy reservations or savings plans, and are the ones we have being used?

| Term | Meaning |
|---|---|
| **Commitment coverage** | Share of eligible usage cost covered by reservations or savings plans (amortized). On-demand spend is the opportunity. Eligible means compute and database categories a commitment can cover; storage, networking and similar usage is left out of the percentage |
| **Utilization** | How much of a commitment is actually used |
| **Underutilized** | 30-day utilization below 80% (7-day if 30-day isn't available) |
| **Expiring** | Ends within 60 days without auto-renew |
| **Potential monthly savings** | From Azure's purchase recommendations. Reservation and savings plan options are alternatives, so they're never added together |
| **Hybrid Benefit candidates** | Pay-as-you-go Windows or SQL licensing; enable only if you own eligible licenses |
| **MACC burn-down** | Microsoft Azure Consumption Commitment balance, run rate, and the monthly burn needed by the end date (on track / at risk / shortfall). Needs billing-account read access; otherwise shown as not available |

**Why it matters:** rate optimization lowers the price of what you already use without changing
workloads. Unused commitments are money already spent for nothing.

## AI Spend

**Question it answers:** What are our AI workloads costing?

Splits AI cost by resource, model, and meter, and separates **model-token spend** (pay per token) from
**compute spend** (hosted capacity and infrastructure).

**Why it matters:** AI costs grow fast and are driven by usage patterns (prompt size, caching, model
choice) that engineering can change.

## SRE Agent Spend

**Question it answers:** What are our SRE Agents costing?

Splits Azure Agent Unit (AAU) cost per agent into **always-on flow** (a fixed 4 AAUs per agent-hour
while the agent exists) and **active flow** (tokens used while the agent works), and shows headroom
under the monthly AAU limit. See [Estimated cost of running the FinOps reports](COST.md).

**Why it matters:** the tool that watches your spend should be accountable for its own.

## Cost vs Reliability

**Question it answers:** Where are we spending money and still having reliability problems, and where
is it safe to cut?

The **reliability score** is a "pain score" for each resource. It adds up points from three read-only
signals over the report period:

| Signal | Points |
|---|---|
| Azure Monitor alert, Sev0 | 8 |
| Azure Monitor alert, Sev1 | 5 |
| Azure Monitor alert, Sev2 | 3 |
| Azure Monitor alert, Sev3 | 1 |
| Azure Monitor alert, Sev4 | 0.5 |
| Azure Monitor alert, unknown severity | 2 |
| Resource Health event (Unavailable or Degraded) | 4 each |
| Advisor High Availability recommendation | 2 each |

**Higher means more pain**, not more reliable.

| Term | Meaning |
|---|---|
| **Risk band** | High: 10 or more. Medium: 5 to under 10. Low: above 0. None: 0 |
| **Pain per $1K** | Score divided by monthly cost in thousands of dollars; finds cheap resources that cause a lot of trouble. Blank under $10 a month |
| **Invest list** | Score of 10 or more on a resource under $100 a month. Consider investing in resilience before cutting cost |
| **Verify-before-cutting list** | $1,000 or more a month with a score of 0. A safer place to optimize, but check utilization and business criticality first |
| **Join coverage** | Share of costed resources whose signals could be matched by resource ID |

The score is a relative ranking within your environment, not an SLA or uptime metric. Advisor
recommendations show current configuration risk, not past incidents.

**Why it matters:** FinOps is about getting value from cloud spend, not just spending less. Seeing
reliability next to cost stops you cutting something that's already struggling (and causing an
outage), and shows where high spend with no issues is a safer place to optimize.

## Monthly Review

**Question it answers:** How is our FinOps practice doing, and who needs to do what?

Scores a set of FinOps KPIs as **pass**, **warn**, or **fail** against default targets:

| KPI | Pass | Warn |
|---|---|---|
| Cost allocated to an owner | 90% or more | 75% or more |
| Untagged spend | 5% or less | 15% or less |
| Tag hygiene issues | 2% or less | 5% or less |
| Managed scopes with a budget | 100% | 50% or more |
| Budgets over | 0 | 1 |
| Forecast vs budget | 100% or less | 110% or less |
| Commitment coverage | 70% or more | 50% or more |
| Commitment utilization | 95% or more | 80% or more |
| Effective Savings Rate | 20% or more | 10% or more |
| Waste as share of spend | 5% or less | 10% or less |
| Anomaly impact as share of spend | 1% or less | 5% or less |
| Unit cost change | 0% or less | 10% or less |
| Forecast accuracy (error) | Under 12% | 20% or less |
| Savings realization rate | 80% or more | 50% or more |

KPIs with no data are **unknown** and not counted.

| Term | Meaning |
|---|---|
| **FinOps score** | Percentage of known KPIs that pass |
| **Maturity** | **Run** at 80% or more, **Walk** at 50% or more, otherwise **Crawl** |
| **Forecast** | Linear trend with day-of-week seasonality and an 80% confidence band |
| **Next iteration focus** | Up to 3 capabilities with failing, then warning, KPIs to work on next |

Targets can be changed to match what your organization has agreed. The maturity indication is a
quick signal, not a replacement for a formal FinOps assessment.

**Why it matters:** FinOps is an iterative practice. A monthly scorecard shows progress, and routing
each finding to an owner turns the review into action.

## Executive Value

**Question it answers:** What value did cloud spend deliver this quarter, and what do leaders need
to decide?

A quarterly view for executives (FinOps Framework *Executive strategy alignment*), refreshed on the
3rd of January, April, July and October for the quarter that just closed:

- **Spend vs plan**: quarter spend against the budget, the forecast and the prior quarter, by month.
- **Unit cost**: cost per business unit (for example per 1,000 orders) and its trend. A rising total
  with a falling unit cost is healthy growth.
- **Effective Savings Rate (ESR)**: how much less you paid than on-demand list price, from
  reservations, savings plans and negotiated discounts. Unused commitment lowers it. The list-price
  coverage note says how much of the spend had a list price to compare against; below 95% the ESR
  is understated.
- **Realized savings**: each recommendation is tracked from quarter to quarter as **Identified**
  (still open), **Actioned** (closed, cost not down yet), **Realized** (cost dropped by at least
  half the estimate; the saving counted never exceeds the estimate) or **Not realized** (closed for
  over 30 days with no cost drop). A resource flagged by two skills counts once in every total.
The realization rate is realized ÷ estimated savings for closed
  recommendations. The report's last section holds the ledger lines the next quarter reads back;
  the first quarter has no history, so nothing is realized yet.
- **Decisions needed**: commitment purchases and their lock-in tradeoff, reliability investments
  or cost cuts, budgets forecast to overrun, and savings not realized, each with an owner and the
  computed monthly impact.
- **Maturity posture**: the KPI scorecard's crawl/walk/run indication and the KPIs to improve next.

**Why it matters:** identified savings are only a forecast. Showing what was realized, at what
effective rate, against the plan, keeps cloud spend tied to business priorities and investment
decisions.

## References

- [FinOps Foundation: FinOps principles](https://www.finops.org/framework/principles/)
- [FinOps Foundation: FinOps Framework capabilities](https://www.finops.org/framework/capabilities/)
- [Microsoft: FinOps documentation](https://learn.microsoft.com/cloud-computing/finops/)
- [Azure Well-Architected: Cost optimization tradeoffs](https://learn.microsoft.com/azure/well-architected/cost-optimization/tradeoffs)
- [Azure Monitor alerts overview (severity)](https://learn.microsoft.com/azure/azure-monitor/alerts/alerts-overview)
- [Azure Resource Health overview](https://learn.microsoft.com/azure/service-health/resource-health-overview)
- [Azure Advisor reliability recommendations](https://learn.microsoft.com/azure/advisor/advisor-high-availability-recommendations)
- [Azure Cost Management tag inheritance](https://learn.microsoft.com/azure/cost-management-billing/costs/enable-tag-inheritance)

The exact rules live in each skill's `SKILL.md` and Python helper under
[`plugins/finops/skills`](../plugins/finops/skills). If a default changes in code, the test
`tests/test_reports_doc.py` fails until this guide is updated.
