# Changelog

All notable changes to the **finops** plugin for Azure SRE Agent (`dmauser/finops-sre-agent-pack`) are
documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres
to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

## [0.4.4] - 2026-12-08

Calculation fixes from an audit of the deterministic helpers, and installer hardening. Several
reports could show a wrong number or status; each fix has a regression test.

### Fixed

- **Waste savings no longer disappear**: Cost Optimization and the KPI scorecard dropped a waste
  finding whenever rightsizing listed the same resource, even as a no-savings *review* row. An idle
  $250 gateway showed $0 of savings and a passing waste KPI. Only a rightsizing row that claims a
  saving now replaces the waste finding.
- **Rightsizing savings are no longer overstated**: Advisor's own estimate replaces the 50%
  one-size-down heuristic even when it is lower (the larger of the two was used). An estimate is
  capped at the resource's current cost. A recommendation that measured utilization contradicts is
  still listed but claims no savings, so it never reaches a total. Idle resources keep their full
  cost as the saving.
- **Budget status**: a budget with no readable amount is `unknown`, not `on_track`, and stays out
  of the portfolio total. Amounts supplied as numeric strings are read. The run-rate forecast
  counts only complete days, because cost data lags: on the second day of a month the forecast was
  half the true run rate.
- **Budget totals count the same spend once**: a filtered budget, or a second budget, on the same
  scope is nested under the budget that covers it, and a subscription budget is nested under its
  management-group budget when `management_group_subscriptions` is supplied (a warning says so
  when it is not). Totals cover one time grain, so a monthly and an annual amount are never added;
  the scorecard compares the month-end forecast with monthly budgets only.
- **Resource ids and resource-group names are matched case-insensitively**: billing data mixes
  their casing. A resource group reported as `rg-prod` one day and `RG-PROD` the next produced a
  drop and a spike on flat spend, and split one resource's cost in the rightsizing, waste and AI
  reports.
- **Commitment coverage uses eligible usage**: the percentage is measured against compute and
  database categories a commitment can cover (plus any category that shows covered cost), not all
  usage. Fully reserved compute beside a large storage bill showed 10%. `coverage_pct_all_usage`
  keeps the old figure and `eligible_meter_categories` overrides the list.
- **Commitment recommendations stay inside the boundary**: a recommendation computed for a
  subscription outside the managed scopes is excluded with a warning, and a Single-scope
  recommendation is an alternative to a Shared-scope one for the same SKU instead of being added.
- **Savings ledger**: a resource flagged by two skills counts once in identified and realized
  savings. Deleting a $250 resource could show $500 realized, or a 50% realization rate.
- **Allocated KPI**: shared cost that reached no owner is no longer counted as allocated.
- **SRE Agent idle hint**: active AAU is scaled to 30 days before it is compared with the
  threshold, and at least three billed days are required. A busy agent with a short billed window
  was called idle.
- **Cost estimator**: the delta of an update or replace is the list-price change, so a change that
  keeps the SKU nets to zero on a discounted or reserved resource. The actual run-rate is still
  reported, and remains the baseline for a delete or when the before-state cannot be priced.

- **A task that cannot be paused is not left running**: new scheduled tasks are created Paused by
  pausing them after creation. If the pause fails after three tries the installer now deletes the
  task and stops; if the delete also fails it names the task as Active. Before, the task stayed
  Active and ran on its schedule.
- **Installer errors say what failed**: API calls have connect and total timeouts and report the
  method, path and curl exit code. A GET is retried on a transit failure or HTTP 429/502/503/504;
  a request that changes something is never repeated. A failed role assignment shows what `az`
  reported, and a denied clone-status read stops at once instead of timing out.

### Changed

- **Re-running the installer keeps your settings**: an installed task keeps its schedule, model
  tier, email recipient and GitHub repository unless the matching variable is set, and the installer
  prints each value it kept. Before, a re-run without the original variables moved schedules back
  to the defaults and turned email off. `RESET_TASK_SETTINGS=1` applies the pack defaults. The
  subagent keeps connectors and MCP tools it already has.
- **The retired rightsizing task is removed only with its replacement**: *Rightsizing Review
  (Weekly)* is deleted only when `rightsizing-savings-report` is among the selected tasks.
- **Budget Status report** shows the *unknown* count, says when budgets on another period are left
  out of the portfolio total, and carries the management-group overlap warning.
- **Sample reports** regenerated; the Commitments sample uses realistic meter categories.

### Added

- **`PLUGIN_AUTO_UPDATE`** (default `1`): set `0` with `PLUGIN_SOURCE=direct` to keep the plugin on
  the installed commit instead of following the source repository. The docs describe installing
  from a reviewed fork.
- **Uninstall guide** in `docs/ONBOARDING.md`: tasks, subagent, plugin, token revocation, and the
  subscription and tenant role assignments that outlive the resource group.
- **Installer tuning**: `API_CONNECT_TIMEOUT`, `API_MAX_TIME`, `API_GET_ATTEMPTS`,
  `API_RETRY_SECONDS`.

### Security

- **The access token is no longer a command-line argument**: both scripts pass it to curl in an
  owner-only file that is removed on exit, so other local users and command-line logging cannot
  read it. This needs curl 7.55 or later.
- **Monitoring Contributor is disclosed**: the deployment grants the agent identity one
  write-capable role, on the agent's own resource group. The onboarding guide, the `deploy.sh`
  header and the Bicep files now say so, and a test pins the full role inventory.
- **Private-fork token guidance**: the docs ask for a fine-grained, read-only token for the one
  repository and say the agent service stores it. They no longer suggest `gh auth token`.

## [0.4.3] - 2026-12-08

Report accuracy fixes, plus checks that keep the samples, the Windows test run, and the evaluation
gates from drifting again.

### Fixed

- **Doughnut legends match their slices**: legend swatches for *Watch* and neutral items now use the
  same colors as the chart. Before, *Warn* in the Monthly Review KPI status chart and *Unallocated*
  in Cost Allocation showed a brown swatch beside an orange slice.
- **Cost Optimization draws each anomaly once**: the *Anomaly impact* chart now shows one dimension,
  the one that explains the most impact (a tie goes to resource, then resource group, then service),
  and its title names it. Before, a spike detected at service, resource group, and resource level
  appeared as three identical bars. The *Cost anomalies* table still lists every dimension, and the
  *Anomalies* card now says that one change can be counted once per dimension.
- **Sample Monthly Review and Executive Value follow the scoring rules**: both gallery samples now
  compute their scorecard with `scorecard.py` and its default targets. The earlier hand-written
  samples showed a 61.1% score and *Walk* with 4 of 9 KPIs passing, which the helper scores as 44.4%
  and *Crawl*. The samples now read *Crawl*, consistent with the other sample reports.
- **Test suite on Windows**: every `read_text()` call names UTF-8. Twelve tests failed on Windows
  with Python earlier than 3.15, where the default codec cannot decode the punctuation in the skills
  and prompts. `render_tasks.py write` also writes UTF-8 explicitly, so regenerating task YAML on
  Windows keeps the dash in each task description intact.
- **Prompt-size evaluation gate**: the gate now measures prompt bytes per scheduled task instead of
  the total, and counts LF bytes on every platform. It had been failing since the pack grew from
  seven scheduled tasks to twelve, although each prompt was still about half its original size.
- **Report counts in the docs**: the README report catalog now lists Executive Value, the repository
  layout says 13 task YAMLs, and the cost guide states that the quarterly Executive Value report
  has no measured estimate yet.

### Changed

- **CI runs more of the checks**: the workflow tests on Linux and Windows, runs the evaluation gates,
  and fetches release tags so the version-bump guard can compare against the newest release. The
  guard now fails in CI when no tags are present instead of passing without checking anything.
- **New regression tests**: committed sample HTML must match the generator output; the sample
  scorecards must follow the documented score and maturity rules; legend swatches must match chart
  colors; and no Python file may read text without naming its encoding.
- **Security policy**: `SECURITY.md` now routes vulnerability reports for this pack to the
  repository's private vulnerability reporting, and reports about Azure SRE Agent itself to MSRC.
- Five sample reports and their gallery screenshots were regenerated, and the renderer hash pins for
  Cost Optimization and Monthly Review were updated.

## [0.4.2] - 2026-12-02

Scheduled reports are now off by default on a new install.

### Changed

- **Scheduled tasks are created Paused**: `install-api.sh` and `deploy.sh` now pause each newly created
  task, so a fresh install runs nothing and spends no active flow until you opt in. Opt in with
  `deploy.sh --enable-tasks` or `ENABLE_TASKS=1`, or resume tasks yourself under **Scheduled tasks** in
  the SRE Agent portal. Re-running the installer keeps each existing task's Active or Paused state;
  `ENABLE_TASKS=1` resumes the selected tasks that are paused (combine with `TASK_IDS` to pick them).
  The install summary lists each task's state and how to enable the paused ones.
- Docs (README, onboarding, cost guide, plugin README) describe the paused default and the
  `--enable-tasks` / `ENABLE_TASKS` option, and now count 13 report tasks.

## [0.4.1] - 2026-12-02

Layout polish for the Live Reports and a test suite that passes on Windows.

### Fixed

- **KPI band gaps**: when the headline cards don't fill the last row (for example 7 cards as 4+3, or 9
  as 5+4), the last card now spans the leftover columns. This removes the empty grey tile seen on the
  Commitments and Cost Anomalies reports. The band is capped at the six defined column layouts, so 13
  or more cards no longer produce an unstyled grid.
- **Tablet KPI layout** (641–860 px): the band uses two columns, and an odd last card spans the full
  row. Previously this width range fell back to auto-fit, which could leave holes.
- **Lone doughnut charts**: a doughnut that ends up alone on a full-width row now keeps the chart and a
  bounded legend centered. Previously the legend stretched across the page with values pinned to the
  far edge, for example *Anomalies by lifecycle status*. Mobile still stacks the chart and legend.
- **Windows test runs**: tests that shell out now resolve the real `bash` and Python interpreter
  (`tests/_tooling.py`). This avoids the WSL `System32\bash.exe` stub and the Microsoft Store
  `python3` alias. The tests also use forward-slash paths for bash, temp files instead of
  `/dev/stdin` / `/dev/stdout`, and byte-mode stdin so the confirmation prompt isn't sent as `yes\r`.
  The full suite now passes on Windows as well as Linux.

### Changed

- Sample reports and gallery screenshots were regenerated with the new layout. The renderer HTML hash
  pins were updated, and a regression test covers the KPI last-row fill.

## [0.4.0] - 2026-12-02

Aligns the pack with more of the FinOps Framework capabilities (Rate Optimization, Unit Economics and
value reporting, Data Ingestion, Licensing & SaaS, Anomaly Management, Planning & Estimating, Usage
Optimization).

### Added

- **Effective Savings Rate and realized savings**: `finops-kpi-scorecard/savings.py` computes ESR
  and a savings ledger (identified → actioned → realized). Realized savings are capped at the estimate
  and wait a 30-day grace period. The Monthly Review scorecard gains *Effective savings rate* (target
  20%) and *Savings realization* (target 80%) KPIs.
- **Executive Value report** (`executive-value-report`, quarterly on the 3rd of Jan/Apr/Jul/Oct): a
  leadership report of spend, unit cost, ESR, realized versus identified savings, and the top
  decisions. Includes a sample report and screenshot.
- **Pre-deployment cost estimator** (new `finops-cost-estimator` skill, 16 skills total): estimates
  monthly cost for a planned deployment from Azure Retail Prices, compares the estimate with the
  budget, and later checks the estimate against actual spend. The skill is read-only.
- **Licensing & SaaS spend**: Cost Allocation now reports Azure Marketplace spend by publisher,
  offer, and plan, with owners and month-over-month change. It flags unowned offers, new offers, and
  fast growth.
- **FOCUS 1.2 mapping**: the cost-allocation skill maps Microsoft FOCUS 1.2-preview exports
  (`ChargeCategory`, `PublisherName`, `x_` columns) and notes the changes in FOCUS 1.3 and 1.4.
- **Anomaly lifecycle**: each anomaly gets a stable ID and moves through new, open, acknowledged,
  root caused, resolved, or recurring across runs. State is kept in agent memory. The Cost Anomalies
  report adds mean time to acknowledge and to resolve, unresolved impact, and incident links.
- **MACC burn-down**: the Commitments report tracks Microsoft Azure Consumption Commitment balance,
  run rate, and the monthly burn needed by the end date. It reads the billing-account Lots API and is
  shown as *not available* when the agent can't read the billing account.
- **Storage tier and lifecycle review**: Waste Cleanup lists storage accounts with rarely read Hot
  data, no lifecycle policy, geo-redundancy outside production, or large noncurrent versions.
  Tiering savings are net of access and early-deletion charges and are not added to the savings
  total.

### Changed

- The cost-allocation, cost-anomaly, commitment, and waste-finder task prompts collect the new data,
  and the renderer adds the new sections only when that data is present. Existing reports render
  unchanged without it. The new content uses the v0.3.0 dashboard layout: toned KPI cards with
  "vs prior" deltas (unresolved anomalies, MTTR, root-cause rate, Marketplace spend, MACC remaining
  and burn, storage review), half-width charts (anomalies by lifecycle status, Marketplace spend by
  publisher, MACC consumed vs remaining, MACC burn pace), and in-table data bars.
- Documentation counts updated to 16 skills and 13 scheduled Live Reports.

## [0.3.0] - 2026-12-02

### Added

- **Versioning mandate**: every improvement or fix now updates the changelog and increments the
  version in the same commit, because auto-updating agents pull `main` directly. Tests enforce an
  empty `[Unreleased]` section and fail when plugin files change after the newest release tag.

- **Contributor guide**: development setup, issue and PR guidance, skill/report change surfaces,
  testing expectations, and safe synthetic customer scenarios, with a dedicated README section.

### Fixed

- **UsageDetails date ranges** (affects every report that looks back): skills and task prompts now
  request each window with the documented `startDate`/`endDate` query parameters. The previous
  `$filter=properties/usageStart ...` is not a supported filter and is silently ignored, so pulls
  returned only the current billing period. That made the Monthly Review on the 1st-3rd of a month
  cover 1-3 days with no month-over-month, gave the anomaly detector a 2-day baseline early in a
  month, and made Cost Overview "30 days" month-to-date. It also corrects the earlier claim that
  MOSP/MCA subscriptions ignore date filters; verified live on MCA for a full closed month.
- **Monthly Review KPIs**: waste % now divides monthly savings by monthly-normalized spend (a
  3-day period reported 300%); anomaly impact counts each date once, using its largest dimension
  instead of summing meter, resource-group, and resource views of the same spike (reported 248%);
  ordered actions show the KPI name instead of its id.
- **Allocation dimension**: new `choose_dimension` picks the ownership tag (`team`, `owner`,
  `costCenter`, `app`, `service`) that allocates the most spend, with resource-group tag
  inheritance. The Monthly Review and Cost Allocation tasks use it instead of a fixed `team` tag
  that reported 0% allocated when the organization tags by `owner`. `month_over_month` accepts
  the same `inherited_tags`, so variance by owner matches the allocation view.
- **Cost Optimization allocation**: the weekly Cost Optimization report uses `choose_dimension`
  with the same resource-group tag inheritance. Its older rule ranked every recommended tag,
  including `env`, by each resource's own tags only. On the lab that picked `env` (16.2%) over
  `owner` (14.8%), grouping spend by environment rather than by owner.
- **Unit economics source**: the KPI scorecard documents Azure OpenAI/Foundry `TotalCalls` and
  `TotalTokens` platform metrics as a real unit metric for AI spend.
- **Rightsizing stale Advisor rows**: Advisor keeps recommendations for days after a resource is
  deleted. When the caller passes `existing_resource_ids`, those rows are now dropped, and Cost
  Optimization passes the live inventory. On the lab, a deleted VM's $351/month row made up 66% of
  the $535 rightsizing headline.
- **Monthly Review double counting**: a resource flagged by both waste and rightsizing (an idle VPN
  gateway) is counted once in waste % and appears once per owner, with both sources listed.
  Anomaly impact is a cost per day, so it is labeled "/day" and kept out of owner monthly totals.
  Anomalies on a resource group or meter category are shown as scope-level rows instead of "needs
  an owner tag". Owner actions and movers show the resource name with its resource group.
- **Budget portfolio totals**: a resource-group budget inside an unfiltered subscription budget is
  still evaluated and gated, but no longer added to the portfolio total, current, and forecast. The
  lab's $2,330 portfolio counted three resource-group budgets twice. Each budget reports `nested_in`.
- **AI spend meter types**: Defender for AI Services, private endpoints, private DNS, and data
  transfer billed to an AI resource are now `platform` spend instead of model tokens or compute. A
  Foundry hub billing only private networking gets a specific "verify the workspace is in use" hint.
- **Default analysis window**: managed-scope requests the trailing 30 complete days when a report
  does not set a window, instead of the current billing period (the lab's SRE Agent Spend analyzed
  3 days).

### Changed

- **Dashboard Live Report layout** (presentation only; no figure, row, or warning changes): all
  twelve reports now read like a FinOps dashboard. KPI cards can show a sparkline and a "vs prior"
  delta chip, and bands of more than five cards split into balanced rows. Half-width charts and
  tables form a two-column grid. Reports gain extra visuals, such as an allocation coverage
  doughnut, cleanup savings by kind, and a stacked covered vs on-demand commitment chart. Tables
  can show in-cell data bars beside the values and a totals row. The renderer validates the new
  optional fields (`spark`, `delta`, `deltaTone`, `charts`, `layout`, `series`, `stacked`,
  `showValues`, `centerLabel`, `centerValue`, `barColumn`, `totals`). Samples and gallery images
  were regenerated.
- **Professional Live Report design** (presentation only; no figure, row, or warning changes): all
  twelve reports share an Azure executive layout. It has a header with status chips, KPI cards marked
  Good/Watch/Action, and a partial-data banner above the metrics. Data-quality notes move into a
  counted panel. Tables show status badges, readable Azure resource IDs, and collapse when long. Text
  colors meet WCAG AA contrast. Budget Status marks over-budget bars and a 100% budget line. Monthly
  Review colors owner increases and decreases, and falls back to a KPI status chart instead of "No
  data points". The renderer accepts optional chart fields `tones`, `valueFormat`, `orientation`,
  `referenceValue`, and `referenceLabel`. Samples and gallery images were regenerated.
- Restored the pre-Astra v0.2.0 implementation at `d586b1b` through normal reversions.
  The complete deferred hardening is preserved on
  [`archive/astra-hardening-20261030`](https://github.com/dmauser/finops-sre-agent-pack/tree/archive/astra-hardening-20261030)
  (`8406d70`) for report-by-report reconsideration.
- Retained subscription **Monitoring Reader** in deployment IaC instead of restoring
  Monitoring Contributor. Existing lab export infrastructure is retained but its four jobs
  remain Inactive; provisioning definitions remain on the archive branch. Restored the
  pre-Astra plugin auto-update-on policy. See the onboarding rollback note for the live-state
  exceptions and baseline limitations.

### Removed

- Removed the lab-only `FinOps: Export transport canary` scheduled task. The twelve original
  report tasks remain; retained export storage and its four Inactive export jobs are unchanged.

## [0.2.0] - 2026-10-29

### Added

- **Live Reports for anomalies, allocation, waste and commitments**: four renderer adapters and the
  `cost-allocation-report`, `waste-finder-report` and `commitment-report` scheduled tasks; Cost Anomaly
  Detection always saves `FinOps: Cost Anomalies` and emails only when anomalies are found.
- **Microsoft FinOps alignment** (audited against learn.microsoft.com/cloud-computing/finops,
  last reviewed 2026-10-23):
  - **`finops-carbon-optimization`** (15th skill): Azure Carbon Optimization emissions for the
    managed scope — trend, month-over-month change, top items, largest increases, and access gaps.
    The report API is a query POST, so `carbon.py` builds validated requests and a human-run
    read-only script, then analyzes the saved JSON.
  - `finops-kpi-scorecard`: forecast accuracy KPI (`prior_forecast`), `exclude_purchases`, Advisor
    cost score input, benchmarks, next-iteration focus, and `microsoft-finops-practice.md`
    (iterations, maturity, practice operations, onboarding, governance, chargeback).
  - `finops-cost-allocation`: `microsoft-allocation-guidance.md` (hierarchy, tag inheritance,
    allocation rules, audit-first tag policy).
  - Microsoft guidance sections in anomaly detection (native anomaly alerts, ARG change
    correlation), budget governance/editor, commitment advisor, rightsizing, waste finder, and
    managed scope (Exports and FinOps hubs at scale).
  - README "Microsoft FinOps alignment" domain map and complementary Microsoft tools.
  - **Forecast accuracy, automatically**: each Monthly Review writes a
    `finops-forecast-record:v1` line with next month's forecast into its Live Report; the next
    review reads it back with `prior_forecast_inputs` (source `recorded`), or rebuilds the forecast
    from the days before the closed month (source `reconstructed`) when no record is readable.
- **`finops-sre-agent`** (14th skill): FinOps for Azure SRE Agent. Attributes Azure Agent Unit (AAU)
  spend per agent, splits always-on flow (4 AAU/agent-hour until deletion) from active flow using
  each agent's read-only `dailyUsageDetails`, breaks active flow down by source (chat, scheduled
  tasks, incidents, incident analysis), ranks the costliest threads, projects month-end use against
  `monthlyAgentUnitLimit`, and flags deleted/stopped-but-billed, idle, consolidation, limit-risk,
  trial-waiver, and premium-model cases. New `build_sre_agent_spend_model` renderer adapter.
- **SRE Agent rollup**: `summarize_optimization(sre_agents=...)` adds SRE Agent spend, always-on share,
  and de-duplicated removable savings (idle/stopped agents *or* consolidation, never both) to the
  Cost Optimization headline and priorities; the Cost Optimization and Monthly Review Live Reports
  gain "SRE Agent spend" and "SRE Agent findings" sections.
- **SRE Agent Spend task** `sre-agent-spend-report` (9th task, Mondays 18:30 UTC): weekly
  `FinOps: SRE Agent Spend` Live Report.
- **Faster UsageDetails paging**: one `az rest` call per page with no Python step between pages;
  new `find_usage_tool_output_chains` / `load_usage_tool_output_pages` rebuild the chain from the
  runtime's saved tool outputs in one step. Timeouts fall back to `%24top=500`/`250` (not `100`), and
  the monthly review pulls the two closed months once and reuses them for every step.
- **Monthly Review Live Report**: `monthly-finops-review` now also saves the `FinOps: Monthly Review`
  Live Report (new `build_monthly_review_model` adapter) while keeping email delivery. The six
  report skills now save their Live Report when run from chat for the full managed scope.
- `docs/ONBOARDING.md`: *Updating an existing deployment* (automated rerun and portal steps).

- **`finops-kpi-scorecard`** (13th skill): month-end and next-month forecast (linear trend with
  weekday seasonality, 80% band, budget status), unit economics (cost per request/order/user and
  trend), a FinOps KPI scorecard with tag and budget governance checks and a crawl/walk/run
  indication, and `route_to_owners` per-owner action lists.
- **Monthly review task** `monthly-finops-review` (8th task, 15:00 UTC on the 1st): scorecard,
  governance checks, forecast, month-over-month variance and owner action lists, emailed when
  `ALERT_EMAIL` is set.
- **Anomaly detection**: cost drops (`kind: drop`), `direction` and `sustained` flags, credits
  excluded from detection and summarized by `summarize_credits`, tag strings parsed.
- **Cost allocation**: tag inheritance (`inherited_tags`), shared-cost split (`shared=`, fully
  loaded cost per owner), `month_over_month` variance with a bridge, and FOCUS/Cost Details export
  mapping guidance.
- Operating-model docs: alert-triggered investigations, owner routing, governance checks and IaC
  pull-request remediation.

- **Automated onboarding**: `plugins/finops/deploy/deploy.sh` with Bicep (`main.bicep`,
  `agent.bicep`) creates the SRE Agent, identity, monitoring and read-only RBAC (including Cost
  Management Reader). It then installs the plugin from the GitHub URL with auto-update, creates
  `finops-investigator`, and schedules the weekly Cost Optimization Live Report. It prompts only
  for agent name, region and resource group.
- `docs/ONBOARDING.md`: side-by-side automated and manual (portal) onboarding guides.
- `install-api.sh`: `PLUGIN_SOURCE=direct` (install-direct, idempotent) and `TASK_IDS` to install a
  subset of scheduled tasks; `render_tasks.py api` honours `TASK_IDS`.

- **`finops-waste-finder`**: finds orphaned and idle non-compute resources: unattached public IPs,
  NAT gateways with no subnets, dead private endpoints, empty load balancers and application
  gateways, unconnected VPN/ExpressRoute gateways, snapshots older than 90 days, orphaned NICs, and
  Log Analytics commitment-tier candidates. Savings are priced from amortized UsageDetails.
- **`finops-commitment-advisor`**: rate optimization. Covers reservation and savings-plan
  utilization, underused and expiring commitments, and purchase recommendations normalized to
  monthly. Reservation and savings-plan options are shown as alternatives and never summed. Also
  reports on-demand vs committed coverage and Azure Hybrid Benefit candidates.
- The cost-optimization report and weekly Live Report now include waste and commitment sections.
  Usage optimization (rightsizing + waste, de-duplicated) is reported separately from rate
  optimization.
- A README section on deploying the pack with SRE Agent: install it as a plugin, set the managed
  scope, grant RBAC, connect the customer's IaC repo as a code source, and set up a FinOps cadence.
- **Sample reports**: `docs/samples/generate_samples.py` builds all 12 Live Reports from fictional
  "Contoso" data through the real skill helpers and renderer. The README gallery now shows these
  samples (`docs/samples/*.html`, `docs/images/reports/*.png`) instead of live customer data.
- **How to read the reports**: new [`docs/REPORTS.md`](docs/REPORTS.md) explains each Live Report in
  plain language: the question it answers, how scores and thresholds are calculated (reliability
  score weights and risk bands, anomaly rules, rightsizing and commitment thresholds, KPI targets,
  maturity levels), and why it matters for FinOps, with public references. A new drift test,
  `tests/test_reports_doc.py`, keeps the documented numbers in sync with the skill code. Linked from
  the README and onboarding guide.
- **Cost estimates**: new [`docs/COST.md`](docs/COST.md) estimates active flow AAU and USD per run
  and per month for each Live Report and for all 12, measured on a lab agent. It explains the always-on
  versus active flow split, states clearly that figures are estimates and your consumption will differ,
  and shows how to enable only the reports you need. Linked from the README and onboarding guide.

### Changed

- The installer default `REPO_SLUG` and the marketplace owner now point to `dmauser/finops-sre-agent-pack`.
- Report tables show short resource names and resource groups instead of full ARM ids (anomalies,
  waste, rightsizing, optimization, Hybrid Benefit); allocation showback columns are labelled with the
  chosen tag dimension.
- **README refresh**: table of contents, architecture diagram, skill capability table, FinOps
  Framework coverage, Live Report catalog with schedules, a report gallery, example prompts, safety
  model, and permissions.
- **Install details**: the README lists the four resources `deploy.sh` creates, every role it
  grants (including the non-read Monitoring Contributor), optional settings, first-run and
  troubleshooting notes, and `az` commands that grant optional roles to the agent's managed
  identity. The GitHub Copilot install prompt now retries a failed clone, targets the managed
  identity, and restores the default `az` subscription.
- **Sub-page review**: skill counts updated to 15, a broken `#rbac` anchor fixed, the Carbon
  Optimization Reader role and a clone-failure troubleshooting row added, stale counts removed.

### Fixed

- **UsageDetails rows sharing an `id` were dropped as duplicates** (every report): Azure reuses one
  UsageDetails `id` across distinct rows (different dates, quantities, costs and tags), so de-duplicating
  by `id` removed about 5% of spend (live lab: $1,380.69 reported vs $1,452.35 in Cost Management) and
  zeroed whole Foundry projects in AI Spend. Row identity is now the full normalized row;
  `filter_usage_details(..., sources=...)` removes only overlap between separate retrievals, and
  `prepare_usage_details` never drops identical rows inside one chain.
- **Waste: unconnected VPN/ExpressRoute gateways missed**: gateways are now evaluated when connections
  were queried but none exist.
- **Concurrent scheduled tasks mixed usage pages**: `find_usage_tool_output_chains` never chains
  outputs from different thread ids (a live Allocation run reported $911 instead of $1,130).
- **Live Report accuracy** (found validating the new reports): Cost Overview merges resource-group
  casing and labels short periods; Rightsizing skips deleted resources and excludes Advisor
  reservation/savings plan recommendations from addressable waste; Commitments request single-scope
  benefit recommendations; Cost vs Reliability merges service casing and blanks pain per $1K below
  $10/month; threshold cells (`>=`/`<=`) stay on one line.
- **Cost Optimization schedule**: `deploy.sh` no longer forces `COST_OPT_CRON` to Mondays 09:00
  UTC. The task now uses the manifest default (Mondays 17:00 UTC) that the README documents.

- **UsageDetails chain isolation**: `find_usage_tool_output_chains` gains `after_timestamp` (ignore
  `tmp/ToolOutputs` files from earlier scheduled-task executions) and `request_url_prefix` (never
  merge chains from other subscriptions or API versions). Production had merged stale pages into a
  28-page chain of mixed dates.
- **MOSP/MCA date filters**: `finops-managed-scope` documents that UsageDetails ignores every date
  filter for MOSP and MCA subscriptions (current billing period only; `billingPeriods` is empty).
  Detect it on the first page, stop retrying, filter client-side, and label results partial.
- **Deterministic inputs**: new `save_finops_input` / `load_finops_input` helpers write Advisor,
  inventory, budget, and tag responses to `tmp/finops-data/<name>.json`, replacing heuristic
  ToolOutputs scanning. The Monthly Review prompt and `finops-kpi-scorecard` use them.
- `install-api.sh` (`PLUGIN_SOURCE=direct`): rerunning on an agent with an existing direct install now
  refreshes the plugin to the latest commit instead of skipping it, so new skills are picked up.

- EA UsageDetails: cost is read in billing currency, so non-USD EA costs are no longer mislabelled.
- Optimization analyses use AmortizedCost, so reservation and savings-plan purchases no longer
  distort savings or anomalies.
- Budget evaluation respects Quarterly and Annually time grains when computing the period window.

## [0.1.0] - 2026-08-06

### Added

- Initial FinOps pack by [nirmash](https://github.com/nirmash/finops-sre-agent-pack): cost anomaly
  detection, rightsizing advisor (including Container Apps and session pools), cost allocation
  (showback), budget governance and budget editor, cost optimization report, FinOps for AI, and cost
  vs reliability skills; Cost Overview, Rightsizing Savings, Budget Status and Cost Optimization Live
  Reports; the `finops-investigator` agent; managed-scope enforcement; deterministic UsageDetails
  preparation; governed budget planning scripts.

[Unreleased]: https://github.com/dmauser/finops-sre-agent-pack/compare/v0.4.4...HEAD
[0.4.4]: https://github.com/dmauser/finops-sre-agent-pack/compare/v0.4.3...v0.4.4
[0.4.3]: https://github.com/dmauser/finops-sre-agent-pack/compare/v0.4.2...v0.4.3
[0.4.2]: https://github.com/dmauser/finops-sre-agent-pack/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/dmauser/finops-sre-agent-pack/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/dmauser/finops-sre-agent-pack/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/dmauser/finops-sre-agent-pack/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/dmauser/finops-sre-agent-pack/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/dmauser/finops-sre-agent-pack/releases/tag/v0.1.0
