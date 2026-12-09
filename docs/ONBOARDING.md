# Onboarding the FinOps SRE Agent

Two supported paths produce the same result: an Azure SRE Agent with the sixteen FinOps skills
(plugin), the read-only `finops-investigator` subagent, a scheduled task that keeps a Live Report
fresh, and read-only cost RBAC.

| | **Option A: Automated** | **Option B: Manual (portal)** |
|---|---|---|
| Effort | One command, ~10 minutes | ~30 minutes of portal steps |
| Creates the agent resource | Yes (Bicep) | You create it in the portal |
| Plugin, subagent, task, RBAC | Yes | Step by step below |
| Needs a shell | bash with `az`, `curl`, `python3` | No (Cloud Shell only for an optional render step) |
| Best for | Repeatable demos, new customers, CI | Locked-down tenants, learning the moving parts |

The paths can be mixed. For example, create the agent in the portal, then run the automated script
against it: the script detects the existing agent and adds only what is missing.

## What gets deployed

| Component | Detail |
|---|---|
| Resource group | Default `SRE-FinOps-Demo` |
| SRE Agent (`Microsoft.App/agents`) | Default `sre-finops-demo` in `centralus`. Access level Low, Review action mode, model *Automatic*, Stable channel, 10,000 monthly agent units, Limited sandbox egress |
| User-assigned managed identity | Used for actions and the knowledge graph. Managed resources = the subscription |
| Log Analytics + Application Insights | Agent telemetry |
| Agent identity RBAC (subscription) | Reader, Monitoring Reader, Log Analytics Reader, **Cost Management Reader** |
| Agent identity RBAC (agent resource) | Reader, so every run can read the managed scope |
| Agent identity RBAC (agent's resource group) | **Monitoring Contributor**, on that resource group only. This is the standard SRE Agent monitoring setup and the **only write-capable role** the deployment grants. No FinOps skill uses it, and `finops-investigator` has no Azure write tool; the base agent runs under the same identity, so it is listed here rather than left for you to find in [`agent.bicep`](../plugins/finops/deploy/agent.bicep) |
| Your RBAC | **SRE Agent Administrator** on the agent (data-plane access) |
| Plugin `finops` | Installed from `https://github.com/dmauser/finops-sre-agent-pack`, path `plugins/finops`, **auto-update on** (set `PLUGIN_AUTO_UPDATE=0` to turn it off), 16 skills |
| Subagent `finops-investigator` | Instructions, exactly five read-only tools, the FinOps skills plus `live_report_authoring` |
| Scheduled task | `FinOps: Cost Optimization (Live Report, Weekly)`, Mondays 17:00 UTC, **Autonomous**, response agent `finops-investigator` |
| Live Report | `FinOps: Cost Optimization` in Operations Hub. Created on the task's first run and refreshed on every run after that |

> **A Live Report refreshes only while its scheduled task exists and is Active.** A report saved
> from chat is a one-time snapshot. Both paths below create the task.

### Lab rollback and deferred hardening (2026-10-30)

The FinOps implementation is restored to the pre-Astra v0.2.0 baseline
(`d586b1bb67855fe34d70c49a9cf2303b968795f3`) using normal reverts, not rewritten Git history.
The deferred hardening remains on
[`archive/astra-hardening-20261030`](https://github.com/dmauser/finops-sre-agent-pack/tree/archive/astra-hardening-20261030)
at `8406d70788cda188cb156cc82ac6fa2f4a89fdd3` for report-by-report review. Baseline limitations
return with this rollback; the archived production-hardening claims do not describe this version.

The retained exceptions are deliberate: subscription monitoring stays **Monitoring Reader**
(including in `deploy/main.bicep`), and the existing lab export storage, containers, read access
and four export schedules remain deployed with every export schedule **Inactive**. Their
provisioning definitions remain on the archive branch in `plugins/finops/deploy/exports.bicep`
and `export-storage.bicep`; do not delete their data or enable ingestion as part of redeployment.
Disabled exports stop scheduled generation, not storage charges for retained data. No export
connector is installed. Plugin **auto-update is on**, matching the original setup.
The temporary `FinOps: Export transport canary` scheduled task is removed, not retained paused.

The rollback restores the original investigator and twelve task definitions, preserving their
IDs, schedules and recipients. A one-time run of those jobs regenerates the saved dashboards
using the restored code and current data, retaining report IDs and version/execution history.
Those runs consume normal SRE Agent AAUs. Private live backups are operational evidence, not
repository fixtures.

---

## Option A: Automated

Prerequisites:

- `az login` as an identity with **Owner**, or Contributor plus User Access Administrator, on the
  subscription.
- A bash shell with `az`, `curl` and `python3`: WSL, Linux, macOS, or Azure Cloud Shell. Git Bash on
  Windows is supported only for `--dry-run`.
- In Cloud Shell, run `az login --scope https://azuresre.dev/.default` first. Cloud Shell's built-in
  identity cannot get an SRE Agent data-plane token.

```bash
git clone https://github.com/dmauser/finops-sre-agent-pack
cd finops-sre-agent-pack
./plugins/finops/deploy/deploy.sh
```

The script prompts for three values. Press Enter to keep each default:

```text
  Agent name [sre-finops-demo]:
  Region [centralus]:
  Resource group [SRE-FinOps-Demo]:
```

It then runs two phases:

1. **Infrastructure.** [`main.bicep`](../plugins/finops/deploy/main.bicep) and
   [`agent.bicep`](../plugins/finops/deploy/agent.bicep) create the resource group, identity,
   monitoring, the agent, and the RBAC grants.
2. **Agent configuration.** [`install-api.sh`](../plugins/finops/install-api.sh) runs with
   `PLUGIN_SOURCE=direct`. It installs the plugin from the GitHub URL with auto-update on, upserts
   `finops-investigator`, and creates the scheduled task(s) as Autonomous on that subagent.

Re-running is safe. An existing agent is never re-provisioned, so its identity and settings are
kept, and phase 2 only upserts: tasks that already exist keep their schedule, model tier, email
recipient and state (see [Updating an existing deployment](#updating-an-existing-deployment)).

### Options

| Flag / variable | Default | Purpose |
|---|---|---|
| `-n` / `SRE_AGENT_NAME` | `sre-finops-demo` | Agent name |
| `-l` / `LOCATION` | `centralus` | Region; must be a region that supports SRE Agent (e.g. `eastus2`, `swedencentral`, `uksouth`, `australiaeast`) |
| `-g` / `RESOURCE_GROUP` | `SRE-FinOps-Demo` | Resource group, created if missing |
| `-s` / `SUBSCRIPTION_ID` | current `az` subscription | Target subscription |
| `--tasks` / `TASK_IDS` | `cost-optimization-report` | Comma-separated task ids, or `all` for all 13 tasks (each saves a Live Report; anomaly alerts and the monthly review also email) |
| `--enable-tasks` / `ENABLE_TASKS=1` | off (tasks created **Paused**) | Start new tasks Active and resume selected paused ones. Without it, resume tasks yourself in the portal |
| `COST_OPT_CRON` | `0 17 * * 1` (manifest default) | Cost Optimization schedule (UTC). Other tasks use their own `*_CRON` variables; see `task-manifest.json` |
| `ALERT_EMAIL`, `GITHUB_REPO` | unset | Email delivery and change correlation for the email-review tasks |
| `GRANT_COMMITMENT_READERS=1` | off | Also grant tenant-level Reservations Reader and Savings plan Reader (needs elevated access) |
| `REPO_SLUG` | `dmauser/finops-sre-agent-pack` | Install the plugin from your fork |
| `PLUGIN_AUTO_UPDATE` | `1` (on) | `1`: the installed skills follow the source repository's `main`. `0`: they stay on the installed commit until you re-run the script. To control what runs on your agent, fork the repository and use `REPO_SLUG=<owner>/<fork> PLUGIN_AUTO_UPDATE=0` |
| `GITHUB_PAT` | unset | Token for a private fork. Use a fine-grained PAT limited to that repository with Contents: Read-only; the agent service stores it |
| `RESET_TASK_SETTINGS=1` | off | On a re-run, overwrite existing tasks' schedule, model tier, email recipient and GitHub repository with the pack defaults and the variables set for that run |
| `FORCE_INFRA=1` | off | Re-run Bicep even though the agent exists |
| `-y` | prompt | Accept defaults without prompting (CI) |
| `--dry-run` | | Validate inputs and the template; change nothing |

Each task adds active flow AAU cost to the agent. Enable only the reports you need; see
[Estimated cost of running the FinOps reports](COST.md) for estimates and disclaimers. To understand
the scores, thresholds, and terms in each report, see [How to read the FinOps reports](REPORTS.md).

Task ids: `cost-anomaly`, `cost-overview-report`, `rightsizing-savings-report`,
`budget-status-report`, `cost-optimization-report`, `ai-spend-report`,
`sre-agent-spend-report`, `cost-vs-reliability-report`, `cost-allocation-report`,
`waste-finder-report`, `commitment-report`, `monthly-finops-review`, `executive-value-report`.

```bash
# Everything, non-interactive, in another region
./plugins/finops/deploy/deploy.sh -y -n contoso-finops -l eastus2 -g rg-finops --tasks all

# Validate only
./plugins/finops/deploy/deploy.sh --dry-run
```

**Already have an agent?** Point the script at it with `-n` and `-g`. Phase 1 is skipped, and the
plugin, subagent, tasks and RBAC are added.

The tasks are created **Paused** unless you passed `--enable-tasks`, so nothing runs or adds active
flow cost until you opt in. After the script finishes, open **Scheduled tasks**, **Resume** the tasks
you want, and select **Run now** to produce the first report instead of waiting for the schedule (see
[Verify](#6-verify)). Re-running the script keeps each task's current Active or Paused state.

---

## Option B: Manual (portal)

### 1. Create the agent

1. In the Azure portal, search for **Azure SRE Agent** and select **Create**.
2. Choose the subscription, then set:
   - Resource group: `SRE-FinOps-Demo`
   - Agent name: `sre-finops-demo`
   - Region: `centralus`
   - Application Insights: **Create new**
3. Select **Create** and wait for **Succeeded** (about 2–5 minutes). The portal creates the
   user-assigned identity and makes you SRE Agent Administrator.
4. Open the agent at [sre.azure.com](https://sre.azure.com). In its **managed resources** settings,
   add the subscription or resource groups to analyze. Every FinOps skill is bounded by this list,
   and scheduled runs fail closed without it.

### 2. Grant read-only cost access

The roles below go to the agent's **user-assigned** managed identity, named `<agent>-<suffix>` on
the agent's Identity blade. The system-assigned identity is not used for this.

1. In **Subscriptions → your subscription → Access control (IAM) → Add role assignment**, assign
   **Cost Management Reader** to that identity.
2. On the agent resource's **Access control (IAM)**, assign **Reader** to the same identity, so each
   run can read the managed scope.
3. Optional: ask a Global Administrator with elevated access to grant **Reservations Reader** at
   `/providers/Microsoft.Capacity` and **Savings plan Reader** at
   `/providers/Microsoft.BillingBenefits`. These enable the commitment inventory section.

### 3. Install the plugin (skills)

In sre.azure.com, go to **Builder → Plugins → Install from URL**:

| Field | Value |
|---|---|
| Source URL | `https://github.com/dmauser/finops-sre-agent-pack` (or your fork) |
| Path in repo | `plugins/finops` |
| Authentication | Host default for the public repo, or a PAT for a private fork |
| Auto-update | **On**, so skills follow `main` |

Wait for the success message, which reports 16 skills.

> A plugin carries **only skills**. It does not create the subagent or the scheduled task, so
> continue with steps 4 and 5.

### 4. Create the `finops-investigator` subagent

1. Render the YAML with your agent's resource ID, for example in Cloud Shell:

   ```bash
   python3 plugins/finops/agents/render_agent_yaml.py \
     --agent-resource-id /subscriptions/<sub>/resourceGroups/SRE-FinOps-Demo/providers/Microsoft.App/agents/sre-finops-demo \
     > finops-investigator.yaml
   ```

   Or copy [`agents/finops-investigator.yaml`](../plugins/finops/agents/finops-investigator.yaml) and
   replace `{{AGENT_RESOURCE_ID}}` yourself.
2. In **Agent Canvas → Create → Custom agent → YAML**, paste the file and select **Create**.
3. Confirm that **Tools** lists exactly `RunAzCliReadCommands`, `ExecutePythonCode`, `ListReports`,
   `GetReport`, `SaveReport`. An empty tool list inherits every tool, including write tools.

To fill in the **Form** tab field by field instead, see
[Agent](../plugins/finops/README.md#agent).

### 5. Create the scheduled task that refreshes the report

1. Render the exact task definition:

   ```bash
   TASK_AGENT_NAME=finops-investigator \
   TASK_IDS=cost-optimization-report \
   COST_OPT_CRON="0 17 * * 1" \
   AGENT_RESOURCE_ID=/subscriptions/<sub>/resourceGroups/SRE-FinOps-Demo/providers/Microsoft.App/agents/sre-finops-demo \
   python3 plugins/finops/scheduled-tasks/render_tasks.py api > finops-tasks.json
   ```

2. In **Scheduled tasks → Create scheduled task**, copy the rendered fields:

   | Portal field | Value |
   |---|---|
   | Task name | `FinOps: Cost Optimization (Live Report, Weekly)` |
   | Instructions | the rendered `agentPrompt`, pasted unedited |
   | Schedule | custom cron `0 17 * * 1` (UTC) |
   | Response custom agent | `finops-investigator` |
   | Agent autonomy level | **Autonomous**. The portal defaults to Review, which stalls unattended runs |
   | Date range / Run limit | leave unset |

3. Add other report tasks the same way if you want them. See
   [Manual scheduled tasks](../plugins/finops/README.md#manual-scheduled-tasks) for every field, and
   for how to fix a task that was created from chat.

### 6. Verify

1. In **Scheduled tasks**, make sure the task is **Active** (resume it if the installer created it
   Paused), then select **Run now**.
2. When the run finishes, open **Operations Hub → Live Reports → FinOps: Cost Optimization** and
   check that **Refreshed** shows the current time.
3. In chat, type `/agent`, select `finops-investigator`, and ask
   *"Use finops-waste-finder on my subscription"*.

---

## After onboarding: run the practice

Both paths install the reports. To run FinOps as a monthly operating rhythm, also:

- Install the monthly review task: `deploy.sh --tasks cost-optimization-report,monthly-finops-review`,
  or create `FinOps: Monthly Review (KPI Scorecard)` by hand from
  [`monthly-finops-review.yaml`](../plugins/finops/scheduled-tasks/monthly-finops-review.yaml).
  Set `ALERT_EMAIL` to email it.
- Ask for the scorecard on demand: *"Use finops-kpi-scorecard: forecast this month, score our FinOps
  KPIs and give each team its action list"*.
- Route budget and anomaly alerts to the agent with an incident response plan, and connect your IaC
  repository as a code source for remediation pull requests. See
  [Operating model](../plugins/finops/README.md#operating-model).

---

## Updating an existing deployment

When `main` gains skills, subagent changes or tasks, bring an agent up to date the same way you
onboarded it.

**Automated.** Rerun the deploy script against the existing agent. It skips the infrastructure,
refreshes the plugin to the latest commit, upserts `finops-investigator`, and upserts the tasks you
list (existing tasks with the same name are updated in place):

```bash
./plugins/finops/deploy/deploy.sh -n sre-finops-demo -g SRE-FinOps-Demo \
  --tasks cost-optimization-report,monthly-finops-review
```

What a re-run keeps and what it changes:

| Item | On a re-run |
|---|---|
| Task schedule, model tier | Kept, unless you set the task's `*_CRON` / `*_MODEL_TIER` (or `MODEL_TIER`) again |
| Email recipient, GitHub repository | Kept, unless you set `ALERT_EMAIL` / `GITHUB_REPO` again. They are read back from the pack's own wording in the task's instructions; if you rewrote the instructions in the portal, set the variables again |
| Active or Paused state | Kept. `--enable-tasks` resumes the selected paused tasks |
| Task instructions (the prompt) | **Replaced** with the pack's current prompt. Portal edits to a prompt are not kept |
| Subagent connectors and MCP tools | Kept and merged with `FINOPS_CONNECTORS` / `FINOPS_MCP_TOOLS` |
| Subagent instructions, skills, the five core tools | Replaced with the pack's definition |
| Retired `FinOps: Rightsizing Review (Weekly)` task | Deleted only when `rightsizing-savings-report` is among the tasks for that run; otherwise left as is |
| Plugin installed from a marketplace | **Not** refreshed by `deploy.sh` (it installs from the URL); the script says so and leaves it alone. To update it, run `install-api.sh` in its default marketplace mode, which requests the install from the marketplace again, or uninstall the plugin and re-run |

The script prints `= <task>: kept …` for every kept value that differs from the pack default, and
`! <task>: …` when it could not read a value back, with what that value becomes. To apply the pack
defaults instead, add `RESET_TASK_SETTINGS=1`. A task is matched by name: if you installed it with
a custom `*_TASK_NAME`, pass that variable again.

A new task is created and then paused. If the pause fails three times, the script deletes the task
and stops, so a failed run does not leave a task running on its schedule; re-run to create it.

**Manual (portal).**

1. **Skills**: with auto-update on, the plugin follows `main`. To pull immediately, reinstall the
   plugin from the same URL; the installation is refreshed in place and reports the new skill
   count.
2. **Subagent**: open `finops-investigator`, paste the current instructions from
   [`finops-investigator.yaml`](../plugins/finops/agents/finops-investigator.yaml) (replace the
   agent resource ID placeholder), and add any new skill (for example `finops-kpi-scorecard`) to
   its allowed skills.
3. **Tasks**: create any new task (for example the monthly review) from its YAML in
   `plugins/finops/scheduled-tasks/`.
4. **RBAC**: confirm the agent identity still holds **Cost Management Reader** on the subscription.

> A task you created by hand under a different name is not replaced by the installer. Pause or
> delete it so two tasks do not refresh the same Live Report.

---

## Uninstall

Nothing here is run by the scripts; remove what you no longer want by hand. Work from the inside
out: stop the tasks first, and delete the resource group last. The commands are for reference;
check each scope and principal before you run one.

### 1. Remove the pack from the agent (keeps the agent)

In [sre.azure.com](https://sre.azure.com), on the agent:

1. **Scheduled tasks**: delete every task whose name starts with `FinOps:`. Pausing is enough to
   stop the cost; deleting removes the definition.
2. **Agent Canvas** (custom agents): delete `finops-investigator`.
3. **Builder → Plugins**: uninstall the `finops` plugin. If you installed through
   `install-api.sh` in marketplace mode, also remove the `finops-pack` marketplace entry.
4. **Operations Hub → Live Reports**: delete the `FinOps: …` reports if you do not want to keep the
   last snapshots. They stop refreshing once their tasks are gone.
5. If you passed `GITHUB_PAT`, **revoke that token in GitHub** (Settings → Developer settings →
   Personal access tokens). The agent service stored it to clone your fork, and revoking it is the
   step you can verify.

### 2. Remove the role assignments

Record the agent identity's principal ID **before** you delete the resource group. Once the
identity is gone, its role assignments stay behind as orphans and show as *Identity not found* in
**Access control (IAM)**.

```bash
SUB=<subscription-id>
RG=<agent-resource-group>
AGENT=<agent-name>
AGENT_ID=/subscriptions/$SUB/resourceGroups/$RG/providers/Microsoft.App/agents/$AGENT
UAMI_ID=$(az resource show --ids "$AGENT_ID" --query properties.actionConfiguration.identity -o tsv)
MI=$(az identity show --ids "$UAMI_ID" --query principalId -o tsv)

# Everything this identity holds, at every scope, so you can see what will be removed:
az role assignment list --all --assignee "$MI" \
  --query "[].{role:roleDefinitionName, scope:scope, id:id}" -o table
```

Subscription-scope roles granted by `deploy.sh` (or by you for an existing agent). **These are not
deleted with the resource group:**

```bash
for role in "Reader" "Monitoring Reader" "Log Analytics Reader" "Cost Management Reader"; do
  az role assignment delete --assignee "$MI" --role "$role" --scope "/subscriptions/$SUB"
done
# Only if you granted it for carbon reporting:
az role assignment delete --assignee "$MI" --role "Carbon Optimization Reader" --scope "/subscriptions/$SUB"
```

For a management-group boundary, repeat the Cost Management Reader line with
`--scope /providers/Microsoft.Management/managementGroups/<id>`.

Tenant-level commitment readers, if `GRANT_COMMITMENT_READERS=1` was used or you granted them by
hand. Removing them needs the same elevated access as granting them:

```bash
az role assignment delete --assignee "$MI" --role "Reservations Reader" --scope /providers/Microsoft.Capacity
az role assignment delete --assignee "$MI" --role "Savings plan Reader" --scope /providers/Microsoft.BillingBenefits
```

The assignments scoped to the agent or its resource group (Reader and your SRE Agent Administrator
on the agent, Monitoring Contributor on the resource group) go away with the resource group.

### 3. Delete the infrastructure

```bash
az group delete --name "$RG"
```

This deletes the agent, its managed identity, the Log Analytics workspace and Application
Insights. Always-on agent billing stops when the agent is deleted.

### If you deleted the resource group first

The four subscription-scope assignments are still there, pointing at an identity that no longer
exists. Besides being clutter, they block a redeploy: `deploy.sh` with the **same agent name and
resource group** reuses the same role-assignment names for a new identity, and Azure refuses to
change the principal of an existing assignment (`RoleAssignmentUpdateNotPermitted`). Delete the
orphans by ID, then redeploy:

```bash
# Orphans have an empty principalName. Review the list before deleting anything from it.
az role assignment list --scope "/subscriptions/$SUB" \
  --query "[?principalType=='ServicePrincipal' && principalName==''].{role:roleDefinitionName, id:id}" -o table
az role assignment delete --ids <id> [<id> ...]
```

The tenant-level reader assignments are orphaned the same way; find them in the portal under
**Reservations → Access control (IAM)** and **Savings plans → Access control (IAM)**.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `deploy.sh`: *data plane still returns HTTP 403* | SRE Agent Administrator can take a few minutes to propagate. Re-run the script, or check the role on the agent's IAM blade. |
| `deploy.sh` or `install-api.sh` fails because the service cannot clone the repository | Usually transient on the first attempt. Re-run the same command; it does not re-provision the agent and only upserts configuration. For a private fork, set `REPO_SLUG` and `GITHUB_PAT`. |
| Cannot get an `https://azuresre.dev` token | In Cloud Shell, run `az login --scope https://azuresre.dev/.default`, or use WSL or a local shell. |
| `deploy.sh`: infrastructure deployment fails with `RoleAssignmentUpdateNotPermitted` | A resource group with the same agent name was deleted earlier and left its subscription-scope role assignments behind. Remove them: see [If you deleted the resource group first](#if-you-deleted-the-resource-group-first). |
| `install-api.sh`: *got no HTTP response … (curl exit N)* | The agent endpoint could not be reached or did not answer in time. The message names the request that failed; nothing after it was applied. Check the network or proxy and re-run. Raise `API_MAX_TIME` (seconds) for a slow link. |
| `install-api.sh`: *Could not pause the new scheduled task … The task was removed again* | The service did not accept the pause, so the installer deleted the new task instead of leaving it Active. Re-run. If the message says the task **is ACTIVE**, the delete failed too: pause or delete that task in the portal. |
| Region rejected | Pick a region that supports SRE Agent: `az provider show -n Microsoft.App --query "resourceTypes[?resourceType=='agents'].locations"`. |
| Report never refreshes | The task is missing, paused, in **Review** mode, or has a run limit or end date. See step 5. |
| *Commitment inventory unavailable* | Grant Reservations Reader and Savings plan Reader (step 2, optional). |
| Cost sections empty | The user-assigned identity lacks Cost Management Reader, or managed resources are empty. |
| `finops-investigator` missing from `/agent` in chat | The chat loads the agent list only once, when it opens, and caches it. Hard-refresh the page (Ctrl+F5) and start a **New chat**. Type `/agent`, choose **Agent**, and then pick `finops-investigator`. The `/agent` command is hidden in threads that are locked to an agent, such as scheduled-task, incident, or handler threads. To confirm the agent exists, check **Builder > Agent Canvas**. |
