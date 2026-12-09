#!/usr/bin/env bash
#
# install-api.sh — client-side installer for the FinOps package.
#
# Installs EVERYTHING via the SRE Agent's own management API — no srectl, no .NET,
# no private NuGet feed. It does exactly what srectl does under the hood:
#   * gets an AAD token for the SRE Agent first-party scope (https://azuresre.dev/.default)
#   * calls the agent's data-plane endpoint (RBAC-guarded by AuthorizeArmOperation)
#
# It performs these control-plane operations:
#   1. Assign Reader on the agent ARM resource to the     az role assignment create
#      agent's own identity (always; managed-scope read).
#      Optional: Cost Management Reader on the cost
#      transport scopes (MI_OBJECT_ID) and tenant-level
#      Reservations/Savings plan Reader
#      (GRANT_COMMITMENT_READERS=1). No write role.
#   2. Register this repo as a plugin marketplace         POST /api/v2/plugins/marketplaces
#   3. Install the `finops` plugin (server clones + copies POST .../plugins/finops/install
#      the whole skill dir: SKILL.md + detect.py)
#   4. Upsert the read-only FinOps investigator agent    PUT /api/v2/extendedAgent/agents/...
#   5. Upsert the proactive FinOps scheduled tasks       POST/PUT /api/v1/scheduledtasks
#
# Caller identity (az login) must hold the agent's ARM write actions
# (AgentExtendedAgentWrite, AgentScheduledTaskWrite, and AgentScheduledTaskDelete for the one-time
# task retarget migration) — the resource owner does — plus permission to create the Reader role
# assignment on the agent resource.
#
# Re-running keeps what is installed: an existing task keeps its schedule, model tier, email
# recipient, GitHub repository and Active/Paused state unless the matching variable is set, and the
# agent keeps connectors and MCP tools it already has. RESET_TASK_SETTINGS=1 applies pack defaults.
#
# Requires: az (logged in), curl 7.55 or later, python3.
#
# Usage:
#   AGENT_RESOURCE_ID=/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.App/agents/<name> \
#     ./install-api.sh
#   # a private fork needs a GitHub PAT so the agent service can clone it. Use a fine-grained PAT
#   # with read-only Contents on that one repository; the agent service stores it. Export it from
#   # a prompt (read -rs GITHUB_PAT; export GITHUB_PAT) so it stays out of your shell history:
#   AGENT_RESOURCE_ID=<id> ./install-api.sh
#   # portal-equivalent "Install from URL" (auto-update) instead of a marketplace, one task only:
#   PLUGIN_SOURCE=direct TASK_IDS=cost-optimization-report AGENT_RESOURCE_ID=<id> ./install-api.sh
#   # control what runs: install from your own fork and turn auto-update off
#   REPO_SLUG=<owner>/<fork> PLUGIN_SOURCE=direct PLUGIN_AUTO_UPDATE=0 AGENT_RESOURCE_ID=<id> ./install-api.sh
#   # scheduled tasks are created Paused by default; start (or resume) them Active instead:
#   ENABLE_TASKS=1 AGENT_RESOURCE_ID=<id> ./install-api.sh
#   # to create the agent resource itself as well, use deploy/deploy.sh
#
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd -P)"

# ---- Configuration (override via environment) -------------------------------
AGENT_RESOURCE_ID="${AGENT_RESOURCE_ID:-}"       # required ARM id; endpoint and managed scopes are read from it
ENDPOINT="${ENDPOINT:-}"                          # optional consistency check; ARM endpoint remains authoritative
TOKEN_RESOURCE="${TOKEN_RESOURCE:-https://azuresre.dev}"

MARKETPLACE_NAME="${MARKETPLACE_NAME:-finops-pack}"
PLUGIN_NAME="${PLUGIN_NAME:-finops}"
PLUGIN_SOURCE="${PLUGIN_SOURCE:-marketplace}"     # marketplace | direct (portal "Install from URL")
PLUGIN_PATH="${PLUGIN_PATH:-plugins/finops}"      # plugin folder inside the repo (direct mode)
PLUGIN_AUTO_UPDATE="${PLUGIN_AUTO_UPDATE:-1}"     # direct mode: 1 = follow the source repo (default); 0 = stay on the installed commit
TASK_IDS="${TASK_IDS:-all}"                       # comma-separated task ids from task-manifest.json, or "all"
ENABLE_TASKS="${ENABLE_TASKS:-0}"                 # 0 = new tasks start paused (default); 1 = start/resume them Active
RESET_TASK_SETTINGS="${RESET_TASK_SETTINGS:-0}"   # 1 = overwrite installed tasks' schedule/tier/email/repo with pack defaults + this run's variables
SKILL_NAME="${SKILL_NAME:-finops-cost-anomaly-detection}"
REPO_SLUG="${REPO_SLUG:-dmauser/finops-sre-agent-pack}"   # owner/repo (marketplace sourceUrl)
SOURCE_FORMAT="${SOURCE_FORMAT:-copilot}"
GITHUB_PAT="${GITHUB_PAT:-}"                      # set for a private repo; else host-default identity
FINOPS_AGENT_NAME="${FINOPS_AGENT_NAME:-finops-investigator}"
FINOPS_AGENT_MANIFEST="${FINOPS_AGENT_MANIFEST:-$SCRIPT_DIR/agents/finops-investigator.json}"
FINOPS_MCP_TOOLS="${FINOPS_MCP_TOOLS:-}"           # comma-separated connector/tool identifiers
FINOPS_CONNECTORS="${FINOPS_CONNECTORS:-}"         # comma-separated connector names

AGENT_NAME="${AGENT_NAME:-}"                       # compatibility alias for TASK_AGENT_NAME
TASK_AGENT_NAME="${TASK_AGENT_NAME:-${AGENT_NAME:-$FINOPS_AGENT_NAME}}"
SUB_ID_WAS_SET="${SUB_ID+x}"
MODEL_TIER="${MODEL_TIER:-}"                       # tier for every task; unset = new tasks use ReasoningHeavy, installed tasks keep theirs
API_CONNECT_TIMEOUT="${API_CONNECT_TIMEOUT:-15}"   # seconds to connect to the agent endpoint
API_MAX_TIME="${API_MAX_TIME:-120}"                # seconds allowed for one API call
API_GET_ATTEMPTS="${API_GET_ATTEMPTS:-3}"          # tries for a GET that fails in transit or returns 429/502/503/504
API_RETRY_SECONDS="${API_RETRY_SECONDS:-3}"        # pause between those tries, and between pause retries
ALERT_EMAIL="${ALERT_EMAIL:-}"                    # optional; unset keeps results in the task run only
GITHUB_REPO="${GITHUB_REPO:-}"                    # optional owner/repo for change correlation
MI_OBJECT_ID="${MI_OBJECT_ID:-}"                 # agent MI objectId; set to auto-grant Cost Management Reader
GRANT_COMMITMENT_READERS="${GRANT_COMMITMENT_READERS:-0}" # 1 = also grant tenant-level Reservations Reader + Savings plan Reader to MI_OBJECT_ID
TASK_RENDERER="$SCRIPT_DIR/scheduled-tasks/render_tasks.py"

say()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
ok()   { printf '\033[1;32m  ✓ %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m  ! %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31m  ✗ %s\033[0m\n' "$*" >&2; exit 1; }

# ---- 0. Preflight -----------------------------------------------------------
say "Preflight"
command -v az     >/dev/null 2>&1 || die "az (Azure CLI) not found."
command -v curl   >/dev/null 2>&1 || die "curl not found."
command -v python3 >/dev/null 2>&1 || die "python3 not found."
command -v mktemp >/dev/null 2>&1 || die "mktemp not found."
az account show >/dev/null 2>&1 || die "Not logged in to Azure. Run 'az login' first."
[ -f "$FINOPS_AGENT_MANIFEST" ] || die "Agent manifest not found: $FINOPS_AGENT_MANIFEST"
[ -f "$TASK_RENDERER" ] || die "Scheduled-task renderer not found: $TASK_RENDERER"
python3 "$TASK_RENDERER" check || \
  die "Scheduled-task references drifted from the canonical manifest/prompts."
case "$FINOPS_AGENT_NAME" in
  *[!A-Za-z0-9._-]*|'') die "FINOPS_AGENT_NAME must contain only letters, numbers, dot, underscore, or hyphen.";;
esac
[ -z "${FINOPS_EXTRA_TOOLS:-}" ] || \
  die "FINOPS_EXTRA_TOOLS is no longer supported: the FinOps agent core tool set is fixed and read-only."
case "$ENABLE_TASKS" in
  1|true|TRUE|True|yes) ENABLE_TASKS=1;;
  0|false|FALSE|False|no|'') ENABLE_TASKS=0;;
  *) die "ENABLE_TASKS must be 1 (start tasks Active) or 0 (new tasks start paused).";;
esac
case "$PLUGIN_SOURCE" in
  marketplace|direct) ;;
  *) die "PLUGIN_SOURCE must be 'marketplace' or 'direct'.";;
esac
case "$PLUGIN_AUTO_UPDATE" in
  1|true|TRUE|True|yes) PLUGIN_AUTO_UPDATE=1;;
  0|false|FALSE|False|no) PLUGIN_AUTO_UPDATE=0;;
  *) die "PLUGIN_AUTO_UPDATE must be 1 (follow the source repository) or 0 (stay on the installed commit).";;
esac
if [ "$PLUGIN_AUTO_UPDATE" = "1" ]; then AUTO_UPDATE_LABEL="on"; else AUTO_UPDATE_LABEL="off"; fi
if [ "$PLUGIN_AUTO_UPDATE" = "0" ] && [ "$PLUGIN_SOURCE" != "direct" ]; then
  warn "PLUGIN_AUTO_UPDATE=0 has no effect with PLUGIN_SOURCE=marketplace; this installer sets auto-update only for PLUGIN_SOURCE=direct."
fi
case "$RESET_TASK_SETTINGS" in
  1|true|TRUE|True|yes) RESET_TASK_SETTINGS=1;;
  0|false|FALSE|False|no|'') RESET_TASK_SETTINGS=0;;
  *) die "RESET_TASK_SETTINGS must be 1 (apply pack defaults to installed tasks) or 0 (keep their settings).";;
esac
for setting in API_CONNECT_TIMEOUT API_MAX_TIME API_GET_ATTEMPTS API_RETRY_SECONDS; do
  case "${!setting}" in
    ''|*[!0-9]*) die "$setting must be a whole number.";;
  esac
done
[ "$API_GET_ATTEMPTS" -ge 1 ] || die "API_GET_ATTEMPTS must be at least 1."

[ -n "$AGENT_RESOURCE_ID" ] || \
  die "AGENT_RESOURCE_ID is required. ENDPOINT-only installation cannot enforce dynamic managed scope."
if [ -n "$SUB_ID_WAS_SET" ]; then
  warn "SUB_ID is deprecated and ignored; managed scopes come only from AGENT_RESOURCE_ID."
fi
if [ -n "$ALERT_EMAIL" ] && [[ ! "$ALERT_EMAIL" =~ ^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+[.][A-Za-z]{2,}$ ]]; then
  die "ALERT_EMAIL must be a single email address, or unset it to disable email delivery."
fi
if [ -n "$GITHUB_REPO" ] && [[ ! "$GITHUB_REPO" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]]; then
  die "GITHUB_REPO must use owner/repo format, or unset it to disable GitHub correlation."
fi
export AGENT_RESOURCE_ID TASK_AGENT_NAME MODEL_TIER ALERT_EMAIL GITHUB_REPO TASK_IDS RESET_TASK_SETTINGS

if [ -z "$GITHUB_REPO" ]; then
  warn "GITHUB_REPO not set — scheduled anomaly detection will skip GitHub correlation on new tasks; an installed task keeps the repository it has."
fi
if [ -z "$ALERT_EMAIL" ]; then
  warn "ALERT_EMAIL not set — scheduled findings will remain in task results and no email will be sent from new tasks; an installed task keeps the recipient it has."
fi

TEMP_ROOT="${TMPDIR:-/tmp}"
TEMP_ROOT="$(cd "$TEMP_ROOT" 2>/dev/null && pwd -P)" || \
  die "Temporary directory is unavailable: ${TMPDIR:-/tmp}"
case "$TEMP_ROOT" in
  "$REPO_ROOT"|"$REPO_ROOT"/*) TEMP_ROOT="$(cd /tmp && pwd -P)";;
esac
INSTALL_WORK_DIR="$(mktemp -d "$TEMP_ROOT/finops-install.XXXXXXXX")" || \
  die "Could not create secure installer work directory."
chmod 700 "$INSTALL_WORK_DIR" || die "Could not secure installer work directory."
trap 'rm -rf -- "$INSTALL_WORK_DIR"' EXIT

say "Discovering agent endpoint, managed scopes, and identity"
ARM_AGENT_JSON="$(az resource show --ids "$AGENT_RESOURCE_ID" -o json)" \
  || die "Could not read the agent ARM resource: $AGENT_RESOURCE_ID"
DISCOVERY_JSON="$(printf '%s' "$ARM_AGENT_JSON" | python3 -c '
import json
import re
import sys

doc = json.load(sys.stdin)
properties = doc.get("properties")
if not isinstance(properties, dict):
    raise SystemExit("Agent resource is missing properties.")

endpoint = properties.get("agentEndpoint")
if not isinstance(endpoint, str) or not endpoint.strip():
    raise SystemExit("Agent resource properties.agentEndpoint is empty.")

managed = (properties.get("knowledgeGraphConfiguration") or {}).get("managedResources")
if not isinstance(managed, list) or not managed:
    raise SystemExit(
        "Agent resource properties.knowledgeGraphConfiguration.managedResources "
        "must be a nonempty list."
    )

subscription_pattern = re.compile(r"/subscriptions/([^/]+)", re.IGNORECASE)
resource_group_pattern = re.compile(
    r"/subscriptions/([^/]+)/resourceGroups/([^/]+)", re.IGNORECASE
)
management_group_pattern = re.compile(
    r"/providers/Microsoft\.Management/managementGroups/([^/]+)",
    re.IGNORECASE,
)
invalid_path_chars = frozenset("\\?#")


def segment(value, field):
    if not value or value != value.strip():
        raise SystemExit(f"{field} must be nonempty and have no surrounding whitespace.")
    if any(ord(char) < 32 for char in value) or any(
        char in invalid_path_chars for char in value
    ):
        raise SystemExit(f"{field} contains unsafe path characters.")
    return value


def canonicalize_scope(value):
    if any(ord(char) < 32 for char in value) or "\\" in value:
        raise SystemExit("Managed scope contains unsafe path characters.")
    raw = value.strip()
    if raw != "/":
        raw = raw.rstrip("/")

    match = subscription_pattern.fullmatch(raw)
    if match:
        subscription_id = segment(match.group(1), "subscriptionId")
        return f"/subscriptions/{subscription_id}"

    match = resource_group_pattern.fullmatch(raw)
    if match:
        subscription_id = segment(match.group(1), "subscriptionId")
        resource_group = segment(match.group(2), "resourceGroupName")
        return f"/subscriptions/{subscription_id}/resourceGroups/{resource_group}"

    match = management_group_pattern.fullmatch(raw)
    if match:
        management_group = segment(match.group(1), "managementGroupId")
        return (
            "/providers/Microsoft.Management/managementGroups/"
            f"{management_group}"
        )

    raise SystemExit(f"Unsupported managedResources scope ID: {raw}")


scopes = []
seen = set()
for item in managed:
    if isinstance(item, dict):
        lowered = {str(key).casefold(): value for key, value in item.items()}
        item = next(
            (lowered[key] for key in ("id", "resourceid", "scope") if lowered.get(key)),
            None,
        )
    if not isinstance(item, str) or not item.strip():
        raise SystemExit("Every managedResources entry must be a nonempty ARM scope ID string.")
    scope = canonicalize_scope(item)
    key = scope.casefold()
    if key not in seen:
        seen.add(key)
        scopes.append(scope)
if not scopes:
    raise SystemExit("No supported managedResources scopes remain after normalization.")

identity = doc.get("identity")
if not isinstance(identity, dict):
    raise SystemExit("Agent resource is missing its user-assigned identity.")
uamis = identity.get("userAssignedIdentities")
if not isinstance(uamis, dict) or len(uamis) != 1:
    raise SystemExit("Agent resource must have exactly one user-assigned identity.")
uami_resource_id, uami_details = next(iter(uamis.items()))
if not isinstance(uami_resource_id, str) or not uami_resource_id.strip():
    raise SystemExit("Agent user-assigned identity resource ID is empty.")
inline_principal_id = ""
if isinstance(uami_details, dict):
    value = uami_details.get("principalId")
    if isinstance(value, str):
        inline_principal_id = value.strip()

json.dump(
    {
        "endpoint": endpoint.strip().rstrip("/"),
        "managedScopes": scopes,
        "uamiResourceId": uami_resource_id.strip(),
        "inlinePrincipalId": inline_principal_id,
    },
    sys.stdout,
)
')" || die "Agent endpoint/managed-scope/identity discovery failed."

ARM_ENDPOINT="$(printf '%s' "$DISCOVERY_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["endpoint"])')"
if [ -n "$ENDPOINT" ] && [ "${ENDPOINT%/}" != "$ARM_ENDPOINT" ]; then
  die "ENDPOINT does not match properties.agentEndpoint on $AGENT_RESOURCE_ID."
fi
ENDPOINT="$ARM_ENDPOINT"
FINOPS_MANAGED_SCOPES_JSON="$(printf '%s' "$DISCOVERY_JSON" | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["managedScopes"], separators=(",",":")))')"
MANAGED_SCOPES=()
while IFS= read -r scope; do
  [ -n "$scope" ] && MANAGED_SCOPES+=("$scope")
done < <(printf '%s' "$FINOPS_MANAGED_SCOPES_JSON" | python3 -c 'import json,sys; print(*json.load(sys.stdin), sep="\n")')
[ "${#MANAGED_SCOPES[@]}" -gt 0 ] || die "No normalized managed scopes were discovered."

COST_READER_SCOPES=()
while IFS= read -r scope; do
  [ -n "$scope" ] && COST_READER_SCOPES+=("$scope")
done < <(printf '%s' "$FINOPS_MANAGED_SCOPES_JSON" | python3 -c '
import json
import re
import sys

subscription_scope = re.compile(
    r"^/subscriptions/([^/]+)(?:/resourceGroups/[^/]+)?$",
    re.IGNORECASE,
)
result = []
seen = set()
for scope in json.load(sys.stdin):
    match = subscription_scope.fullmatch(scope)
    transport_scope = f"/subscriptions/{match.group(1)}" if match else scope
    key = transport_scope.casefold()
    if key not in seen:
        seen.add(key)
        result.append(transport_scope)
print(*result, sep="\n")
')
[ "${#COST_READER_SCOPES[@]}" -gt 0 ] || die "No Cost Management transport scopes were derived."

UAMI_RESOURCE_ID="$(printf '%s' "$DISCOVERY_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["uamiResourceId"])')"
UAMI_PRINCIPAL_ID="$(printf '%s' "$DISCOVERY_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["inlinePrincipalId"])')"
if [ -z "$UAMI_PRINCIPAL_ID" ]; then
  UAMI_PRINCIPAL_ID="$(az identity show --ids "$UAMI_RESOURCE_ID" --query principalId -o tsv)" \
    || die "Could not resolve principalId for agent UAMI: $UAMI_RESOURCE_ID"
fi
[ -n "$UAMI_PRINCIPAL_ID" ] || die "Agent UAMI principalId is empty: $UAMI_RESOURCE_ID"

ok "Endpoint: $ENDPOINT"
ok "Managed scopes: ${#MANAGED_SCOPES[@]}"
ok "Cost Management transport scopes: ${#COST_READER_SCOPES[@]}"
ok "Agent UAMI principal: $UAMI_PRINCIPAL_ID"

TOKEN="$(az account get-access-token --resource "$TOKEN_RESOURCE" --query accessToken -o tsv)" \
  || die "Failed to mint token for $TOKEN_RESOURCE. In Azure Cloud Shell the built-in identity cannot issue this audience: run 'az login --scope $TOKEN_RESOURCE/.default' (or run from WSL/a local shell), or create the agent from agents/finops-investigator.yaml (see README)."
[ -n "$TOKEN" ] || die "Empty access token."
# The bearer token never goes on a command line, where other local users and command-line
# logging could read it: printf is a shell builtin, and curl reads the header from this
# owner-only file, which the EXIT trap removes with the rest of the work directory.
AUTH_HEADER_FILE="$INSTALL_WORK_DIR/auth-header"
printf 'Authorization: Bearer %s\n' "$TOKEN" > "$AUTH_HEADER_FILE" || \
  die "Could not write the authorization header file."
chmod 600 "$AUTH_HEADER_FILE" || die "Could not secure the authorization header file."
unset TOKEN
ok "Access token acquired for $TOKEN_RESOURCE"

# api METHOD PATH [json-body-file]  -> sets HTTP_CODE and RESP_BODY
# A request that gets no HTTP response stops the installer with the method, path and curl
# exit code. Only GET is retried (in transit failures and HTTP 429/502/503/504): repeating
# a POST, PUT or DELETE could apply a change twice. API_SOFT_FAIL=1 makes a failed request
# return HTTP_CODE=000 instead of stopping, for callers that must clean up afterwards.
HTTP_CODE=""
RESP_BODY=""
api() {
  local method="$1" path="$2" body="${3:-}"
  local args=(-sS --connect-timeout "$API_CONNECT_TIMEOUT" --max-time "$API_MAX_TIME"
    -w '\n%{http_code}' -X "$method" -H "@$AUTH_HEADER_FILE")
  if [ -n "$body" ]; then args+=(-H "Content-Type: application/json" --data-binary @"$body"); fi
  local out rc attempt=1 attempts=1
  [ "$method" != "GET" ] || attempts="$API_GET_ATTEMPTS"
  while :; do
    rc=0
    out="$(curl "${args[@]}" "$ENDPOINT$path")" || rc=$?
    if [ "$rc" -eq 0 ]; then
      HTTP_CODE="${out##*$'\n'}"
      RESP_BODY="${out%$'\n'*}"
      case "$HTTP_CODE" in
        429|502|503|504) [ "$attempt" -lt "$attempts" ] || return 0;;
        *) return 0;;
      esac
      warn "$method $path returned HTTP $HTTP_CODE (attempt $attempt of $attempts); retrying"
    elif [ "$attempt" -ge "$attempts" ]; then
      HTTP_CODE="000"
      RESP_BODY="no HTTP response (curl exit $rc)"
      [ "${API_SOFT_FAIL:-0}" != "1" ] || return 0
      die "$method $path got no HTTP response from $ENDPOINT (curl exit $rc, $attempt attempt(s)). Nothing after this step was applied; check the network and re-run."
    else
      warn "$method $path got no HTTP response (curl exit $rc, attempt $attempt of $attempts); retrying"
    fi
    attempt=$((attempt + 1))
    sleep "$API_RETRY_SECONDS"
  done
}

# az writes the reason for a failure to stderr; keep it so a failed role assignment can
# say why (missing roleAssignments/write, wrong principal, an az version without a flag).
AZ_ERROR_FILE="$INSTALL_WORK_DIR/az-error.txt"
show_az_error() {
  [ -s "$AZ_ERROR_FILE" ] || return 0
  printf '    az reported:\n' >&2
  sed 's/^/      /' "$AZ_ERROR_FILE" >&2
}

# ---- 1. RBAC ---------------------------------------------------------------
has_exact_role_assignment() {
  local principal_id="$1" role_name="$2" scope_id="$3" assignments
  assignments="$(az role assignment list \
    --assignee-object-id "$principal_id" \
    --role "$role_name" \
    --scope "$scope_id" \
    -o json 2>"$AZ_ERROR_FILE")" || return 2
  printf '%s' "$assignments" | ROLE_NAME="$role_name" SCOPE_ID="$scope_id" python3 -c '
import json
import os
import sys

role = os.environ["ROLE_NAME"].casefold()
scope = os.environ["SCOPE_ID"].casefold()
items = json.load(sys.stdin)
raise SystemExit(0 if any(
    isinstance(item, dict)
    and str(item.get("roleDefinitionName", "")).casefold() == role
    and str(item.get("scope", "")).casefold() == scope
    for item in items
) else 1)
'
}

ensure_exact_role_assignment() {
  local principal_id="$1" role_name="$2" scope_id="$3"
  local check_status create_status=0
  if has_exact_role_assignment "$principal_id" "$role_name" "$scope_id"; then
    ok "$role_name already assigned at exactly $scope_id"
    return
  else
    check_status=$?
    if [ "$check_status" -eq 2 ]; then
      show_az_error
      die "Failed to inspect $role_name assignment at $scope_id."
    fi
  fi

  local create_error="$INSTALL_WORK_DIR/az-create-error.txt"
  az role assignment create \
    --assignee-object-id "$principal_id" \
    --assignee-principal-type ServicePrincipal \
    --role "$role_name" \
    --scope "$scope_id" >/dev/null 2>"$create_error" || create_status=$?

  for i in $(seq 1 10); do
    if has_exact_role_assignment "$principal_id" "$role_name" "$scope_id"; then
      ok "Verified $role_name at exactly $scope_id"
      return
    else
      check_status=$?
      if [ "$check_status" -eq 2 ]; then
        show_az_error
        die "Failed to verify $role_name assignment at $scope_id."
      fi
    fi
    [ "$i" -eq 10 ] || sleep 2
  done
  if [ "$create_status" -ne 0 ]; then
    cp "$create_error" "$AZ_ERROR_FILE"
    show_az_error
  fi
  die "Failed to create/verify $role_name at exactly $scope_id (az exit $create_status)."
}

say "Agent resource Reader RBAC"
ensure_exact_role_assignment "$UAMI_PRINCIPAL_ID" "Reader" "$AGENT_RESOURCE_ID"

say "Cost Management transport Reader RBAC"
if [ -n "$MI_OBJECT_ID" ]; then
  for scope in "${COST_READER_SCOPES[@]}"; do
    ensure_exact_role_assignment "$MI_OBJECT_ID" "Cost Management Reader" "$scope"
  done
else
  warn "MI_OBJECT_ID not set — skipping Cost Management Reader grants on transport scopes."
  warn "The required Reader grant on the agent resource was still enforced."
fi

# Commitment inventory (reservations / savings plans) is tenant-scoped, not subscription-scoped.
# Assigning these roles requires User Access Administrator at the tenant root (elevated access), so
# a failure here is a warning, not fatal: the commitment advisor still reports coverage from
# AmortizedCost rows and purchase recommendations without inventory.
try_tenant_role_assignment() {
  local principal_id="$1" role_name="$2" scope_id="$3"
  if has_exact_role_assignment "$principal_id" "$role_name" "$scope_id"; then
    ok "$role_name already assigned at $scope_id"
    return
  fi
  if az role assignment create \
      --assignee-object-id "$principal_id" \
      --assignee-principal-type ServicePrincipal \
      --role "$role_name" \
      --scope "$scope_id" >/dev/null 2>"$AZ_ERROR_FILE"; then
    ok "Granted $role_name at $scope_id"
  else
    warn "Could not grant $role_name at $scope_id (needs tenant-root User Access Administrator)."
    show_az_error
    warn "Ask a Global Administrator with elevated access to run:"
    warn "  az role assignment create --assignee-object-id $principal_id --assignee-principal-type ServicePrincipal --role \"$role_name\" --scope $scope_id"
  fi
}

say "Commitment inventory Reader RBAC (optional)"
if [ "$GRANT_COMMITMENT_READERS" = "1" ] && [ -n "$MI_OBJECT_ID" ]; then
  try_tenant_role_assignment "$MI_OBJECT_ID" "Reservations Reader" "/providers/Microsoft.Capacity"
  try_tenant_role_assignment "$MI_OBJECT_ID" "Savings plan Reader" "/providers/Microsoft.BillingBenefits"
else
  warn "GRANT_COMMITMENT_READERS!=1 or MI_OBJECT_ID unset — skipping Reservations Reader / Savings plan Reader."
  warn "Without them the commitment report shows 'Commitment inventory unavailable' (coverage still computed)."
fi

# ---- 2. Register the marketplace (marketplace mode) -------------------------
# Direct mode mirrors the portal's Plugins > "Install from URL" and needs no marketplace.
if [ "$PLUGIN_SOURCE" = "marketplace" ]; then
say "Registering marketplace '$MARKETPLACE_NAME' -> $REPO_SLUG"
mk_body="$INSTALL_WORK_DIR/marketplace.json"
MARKETPLACE_NAME="$MARKETPLACE_NAME" REPO_SLUG="$REPO_SLUG" SOURCE_FORMAT="$SOURCE_FORMAT" \
GITHUB_PAT="$GITHUB_PAT" python3 - "$mk_body" <<'PY'
import json, os, sys
owner = os.environ["REPO_SLUG"].split("/", 1)[0]
spec = {
    "sourceType": "github",
    "sourceUrl": os.environ["REPO_SLUG"],
    "owner": {"name": owner},
    "description": "FinOps cost-anomaly pack",
    "sourceFormat": os.environ["SOURCE_FORMAT"],
}
pat = os.environ.get("GITHUB_PAT") or ""
if pat:
    spec["credentials"] = {"authMethod": "pat", "pat": pat}
doc = {"metadata": {"name": os.environ["MARKETPLACE_NAME"]}, "spec": spec}
open(sys.argv[1], "w").write(json.dumps(doc))
PY
# The body can hold the GitHub PAT: remove it as soon as the request returns, whether or not
# it got an HTTP response (API_SOFT_FAIL keeps api from stopping before the removal).
API_SOFT_FAIL=1 api POST /api/v2/plugins/marketplaces "$mk_body"
resp="$RESP_BODY"
rm -f -- "$mk_body"
case "$HTTP_CODE" in
  200|201|202) ok "Marketplace upserted (HTTP $HTTP_CODE)";;
  000) die "Marketplace register request got $resp.";;
  *) die "Marketplace register failed (HTTP $HTTP_CODE): $resp";;
esac

# Wait for the background clone to reach Ready
say "Waiting for repo clone"
for i in $(seq 1 30); do
  api GET "/api/v2/plugins/marketplaces/${MARKETPLACE_NAME}"; resp="$RESP_BODY"
  case "$HTTP_CODE" in
    401|403) die "Reading the marketplace clone status was denied (HTTP $HTTP_CODE): $resp. Your identity needs data-plane access to this agent (SRE Agent Administrator); a new role assignment can take a few minutes to apply.";;
  esac
  status="$(printf '%s' "$resp" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("spec",{}).get("cloneStatus",""))' 2>/dev/null || true)"
  case "$status" in
    Ready)  ok "Clone Ready"; break;;
    Failed) err="$(printf '%s' "$resp" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("spec",{}).get("cloneError",""))' 2>/dev/null)"; die "Clone Failed: $err";;
    *)      printf '  … cloneStatus=%s (%d/30)\n' "${status:-?}" "$i"; sleep 4;;
  esac
  [ "$i" -eq 30 ] && die "Timed out waiting for clone (last status: ${status:-?})"
done

# ---- 3. Install the plugin --------------------------------------------------
say "Installing plugin '$PLUGIN_NAME'"
api POST "/api/v2/plugins/marketplaces/${MARKETPLACE_NAME}/plugins/${PLUGIN_NAME}/install"; resp="$RESP_BODY"
case "$HTTP_CODE" in
  200|201|202) ok "Plugin install requested (HTTP $HTTP_CODE)";;
  *) die "Plugin install failed (HTTP $HTTP_CODE): $resp";;
esac
else
# ---- 2/3. Direct install from the GitHub URL (direct mode) -------------------
say "Installing plugin '$PLUGIN_NAME' directly from https://github.com/$REPO_SLUG ($PLUGIN_PATH)"
api GET /api/v2/plugins/installations
case "$HTTP_CODE" in
  200) ;;
  *) die "Could not list plugin installations (HTTP $HTTP_CODE): $RESP_BODY";;
esac
existing_install="$(printf '%s' "$RESP_BODY" | PLUGIN_NAME="$PLUGIN_NAME" python3 -c '
import json, os, sys
data = json.load(sys.stdin)
items = data if isinstance(data, list) else data.get("value", [])
for item in items:
    spec = item.get("spec") or {}
    if spec.get("pluginName") == os.environ["PLUGIN_NAME"] and spec.get("marketplaceName"):
        print((item.get("metadata") or {}).get("name", "") + " (" + spec["marketplaceName"] + ")")
        break
')" || die "Could not parse plugin installations."
# A marketplace install is left alone. A direct install is re-posted: install-direct is
# idempotent and refreshes the existing installation to the latest commit (new skills included).
if [ -n "$existing_install" ]; then
  warn "Plugin '$PLUGIN_NAME' is already installed from a marketplace: $existing_install. It was NOT reinstalled from the URL, so this run did not refresh its skills or change its auto-update setting; uninstall it first to switch to a direct install."
else
  direct_body="$INSTALL_WORK_DIR/install-direct.json"
  REPO_SLUG="$REPO_SLUG" PLUGIN_PATH="$PLUGIN_PATH" GITHUB_PAT="$GITHUB_PAT" \
  PLUGIN_AUTO_UPDATE="$PLUGIN_AUTO_UPDATE" python3 - "$direct_body" <<'PY'
import json, os, sys
doc = {
    "sourceUrl": "https://github.com/" + os.environ["REPO_SLUG"],
    "pathInRepo": os.environ["PLUGIN_PATH"],
    "autoUpdate": os.environ["PLUGIN_AUTO_UPDATE"] == "1",
}
pat = os.environ.get("GITHUB_PAT") or ""
if pat:
    doc["credentials"] = {"authMethod": "pat", "pat": pat}
open(sys.argv[1], "w").write(json.dumps(doc))
PY
  # As for the marketplace body: this file can hold the PAT, so remove it either way.
  API_SOFT_FAIL=1 api POST /api/v2/plugins/install-direct "$direct_body"
  resp="$RESP_BODY"
  rm -f -- "$direct_body"
  case "$HTTP_CODE" in
    200|201|202)
      printf '%s' "$resp" | python3 -c 'import json,sys; d=json.load(sys.stdin); raise SystemExit(0 if d.get("success") else 1)' 2>/dev/null \
        || die "Direct plugin install failed: $resp"
      ok "Plugin installed or refreshed from URL, auto-update $AUTO_UPDATE_LABEL (HTTP $HTTP_CODE)";;
    000) die "Direct plugin install request got $resp.";;
    *) die "Direct plugin install failed (HTTP $HTTP_CODE): $resp";;
  esac
fi
fi

say "Waiting for all FinOps skills"
for i in $(seq 1 60); do
  api GET /api/v2/plugins/installations
  case "$HTTP_CODE" in
    401|403) die "Listing plugin installations was denied (HTTP $HTTP_CODE): $RESP_BODY";;
  esac
  if printf '%s' "$RESP_BODY" | PLUGIN_SOURCE="$PLUGIN_SOURCE" MARKETPLACE_NAME="$MARKETPLACE_NAME" PLUGIN_NAME="$PLUGIN_NAME" python3 -c '
import json, os, sys
expected = {
    "finops-cost-anomaly-detection",
    "finops-rightsizing-advisor",
    "finops-waste-finder",
    "finops-commitment-advisor",
    "finops-kpi-scorecard",
    "finops-cost-allocation",
    "finops-budget-governance",
    "finops-budget-editor",
    "finops-cost-optimization-report",
    "finops-for-ai",
    "finops-sre-agent",
    "finops-carbon-optimization",
    "finops-cost-vs-reliability",
    "finops-cost-estimator",
    "finops-managed-scope",
    "finops-report-renderer",
}
try:
    data = json.load(sys.stdin)
except Exception:
    raise SystemExit(1)
installations = data if isinstance(data, list) else data.get("value", [])
for item in installations:
    spec = item.get("spec", {})
    if spec.get("pluginName") == os.environ["PLUGIN_NAME"] and (
        os.environ["PLUGIN_SOURCE"] == "direct"
        or spec.get("marketplaceName") == os.environ["MARKETPLACE_NAME"]
    ):
        imported = {skill.get("skillName") for skill in spec.get("importedSkills", [])}
        raise SystemExit(0 if expected <= imported else 1)
raise SystemExit(1)
'; then
    ok "All sixteen FinOps skills ready"
    break
  fi
  printf '  … skills not ready (%d/60)\n' "$i"
  sleep 2
  [ "$i" -eq 60 ] && die "Timed out waiting for all sixteen FinOps skills."
done

# ---- 4. Upsert the FinOps investigator agent -------------------------------
say "Validating agent '$FINOPS_AGENT_NAME'"
api GET "/api/v1/extendedAgent/systemtools?stableOnly=false"
case "$HTTP_CODE" in
  200) ;;
  *) die "Could not list runtime system tools (HTTP $HTTP_CODE): $RESP_BODY";;
esac
FINOPS_PYTHON_TOOL="$(printf '%s' "$RESP_BODY" | python3 -c '
import json
import sys

doc = json.load(sys.stdin)
items = doc if isinstance(doc, list) else doc.get("data", doc.get("value", []))
names = {
    item.get("name")
    for item in items
    if isinstance(item, dict) and isinstance(item.get("name"), str)
}
required = {"RunAzCliReadCommands", "ListReports", "GetReport", "SaveReport"}
missing = sorted(required - names)
if missing:
    raise SystemExit("Missing required FinOps system tools: " + ", ".join(missing))
if "ExecutePythonCode" in names:
    print("ExecutePythonCode")
elif "RunInTerminal" in names:
    print("RunInTerminal")
else:
    raise SystemExit(
        "Missing sandbox execution tool: expected ExecutePythonCode or RunInTerminal"
    )
')" || die "Runtime tool compatibility check failed."
ok "Sandbox execution tool: $FINOPS_PYTHON_TOOL"

# The agent PUT replaces the whole definition. Read the installed one first so connectors and
# MCP tools added in the portal, or by an earlier run with FINOPS_CONNECTORS / FINOPS_MCP_TOOLS,
# are kept instead of being dropped by a re-run that does not repeat those variables.
existing_agent=""
api GET "/api/v2/extendedAgent/agents/${FINOPS_AGENT_NAME}"
case "$HTTP_CODE" in
  200) existing_agent="$INSTALL_WORK_DIR/agent-existing.json"
       printf '%s' "$RESP_BODY" > "$existing_agent";;
  202|404) ;;
  *) die "Could not read the installed agent '$FINOPS_AGENT_NAME' (HTTP $HTTP_CODE): $RESP_BODY";;
esac

agent_body="$INSTALL_WORK_DIR/agent.json"
FINOPS_AGENT_NAME="$FINOPS_AGENT_NAME" \
FINOPS_AGENT_MANIFEST="$FINOPS_AGENT_MANIFEST" \
FINOPS_MCP_TOOLS="$FINOPS_MCP_TOOLS" \
FINOPS_CONNECTORS="$FINOPS_CONNECTORS" \
FINOPS_PYTHON_TOOL="$FINOPS_PYTHON_TOOL" \
FINOPS_EXISTING_AGENT="$existing_agent" \
AGENT_RESOURCE_ID="$AGENT_RESOURCE_ID" \
python3 - "$agent_body" <<'PY'
import json
import os
import sys


def csv_values(name):
    return [value.strip() for value in os.environ.get(name, "").split(",") if value.strip()]


def append_unique(existing, additions):
    result = list(existing or [])
    for value in additions:
        if value not in result:
            result.append(value)
    return result


def installed_values(key):
    """Connector or MCP tool names on the agent as it is installed now."""
    path = os.environ.get("FINOPS_EXISTING_AGENT", "")
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as handle:
            current = json.load(handle)
    except (OSError, ValueError):
        raise SystemExit(
            "Could not parse the installed agent definition, so its connectors and MCP "
            "tools cannot be kept. Nothing was changed."
        )
    if not isinstance(current, dict):
        return []
    for holder in ("properties", "spec"):
        if isinstance(current.get(holder), dict):
            current = current[holder]
            break
    values = current.get(key)
    if not isinstance(values, list):
        return []
    return [value for value in values if isinstance(value, str) and value.strip()]


def keep_installed(key, configured):
    kept = [value for value in installed_values(key) if value not in configured]
    if kept:
        print(f"  = kept installed {key}: {', '.join(kept)}", file=sys.stderr)
    return append_unique(configured, kept)


with open(os.environ["FINOPS_AGENT_MANIFEST"]) as handle:
    doc = json.load(handle)

doc["name"] = os.environ["FINOPS_AGENT_NAME"]
properties = doc.setdefault("properties", {})
manifest_tools = [
    "RunAzCliReadCommands",
    "ExecutePythonCode",
    "ListReports",
    "GetReport",
    "SaveReport",
]
configured_tools = properties.get("tools")
if (
    not isinstance(configured_tools, list)
    or len(configured_tools) != len(manifest_tools)
    or set(configured_tools) != set(manifest_tools)
):
    raise SystemExit(
        "Read-only Azure safety error: properties.tools must contain exactly "
        + ", ".join(manifest_tools)
    )
python_tool = os.environ["FINOPS_PYTHON_TOOL"]
if python_tool not in {"ExecutePythonCode", "RunInTerminal"}:
    raise SystemExit("Unsupported sandbox execution tool: " + python_tool)
properties["tools"] = [
    "RunAzCliReadCommands",
    python_tool,
    "ListReports",
    "GetReport",
    "SaveReport",
]
properties["mcpTools"] = keep_installed(
    "mcpTools", append_unique(properties.get("mcpTools"), csv_values("FINOPS_MCP_TOOLS"))
)
properties["connectors"] = keep_installed(
    "connectors", append_unique(properties.get("connectors"), csv_values("FINOPS_CONNECTORS"))
)
instructions = properties.get("instructions")
if not isinstance(instructions, str) or not instructions.strip():
    raise SystemExit("Agent manifest properties.instructions must be a nonempty string.")
placeholders = ("__AGENT_RESOURCE_ID__", "{{AGENT_RESOURCE_ID}}", "${AGENT_RESOURCE_ID}")
if not any(placeholder in instructions for placeholder in placeholders):
    raise SystemExit(
        "Managed-scope safety error: properties.instructions must contain an "
        "AGENT_RESOURCE_ID placeholder."
    )
required_skills = {
    "finops-managed-scope",
    "finops-cost-anomaly-detection",
    "finops-rightsizing-advisor",
    "finops-waste-finder",
    "finops-commitment-advisor",
    "finops-kpi-scorecard",
    "finops-cost-allocation",
    "finops-budget-governance",
    "finops-budget-editor",
    "finops-cost-optimization-report",
    "finops-for-ai",
    "finops-sre-agent",
    "finops-carbon-optimization",
    "finops-cost-vs-reliability",
    "finops-cost-estimator",
    "finops-report-renderer",
}
configured_skills = properties.get("allowedSkills")
if not isinstance(configured_skills, list) or not required_skills <= set(configured_skills):
    raise SystemExit(
        "Managed-scope safety error: properties.allowedSkills must include all "
        "sixteen FinOps skills."
    )
for placeholder in placeholders:
    instructions = instructions.replace(placeholder, os.environ["AGENT_RESOURCE_ID"])
if python_tool == "RunInTerminal":
    instructions = instructions.replace(
        "use RunAzCliReadCommands and sandbox Python for analysis",
        "use RunAzCliReadCommands and RunInTerminal for sandbox Python analysis",
    )
properties["instructions"] = instructions

with open(sys.argv[1], "w") as handle:
    json.dump(doc, handle)
PY

api PUT "/api/v2/extendedAgent/agents/${FINOPS_AGENT_NAME}?dryRun=true" "$agent_body"
case "$HTTP_CODE" in
  200|201|202|204) ok "Agent definition validated";;
  *) die "Agent validation failed (HTTP $HTTP_CODE): $RESP_BODY";;
esac

say "Upserting agent '$FINOPS_AGENT_NAME'"
api PUT "/api/v2/extendedAgent/agents/${FINOPS_AGENT_NAME}" "$agent_body"
case "$HTTP_CODE" in
  200|201|202|204) ok "Agent upserted";;
  *) die "Agent upsert failed (HTTP $HTTP_CODE): $RESP_BODY";;
esac
rm -f "$agent_body"

say "Waiting for agent registration"
for i in $(seq 1 30); do
  api GET "/api/v2/extendedAgent/agents/${FINOPS_AGENT_NAME}"
  case "$HTTP_CODE" in
    200) ok "Agent ready"; break;;
    202|404) printf '  … agent not ready (%d/30)\n' "$i"; sleep 2;;
    *) die "Agent readiness check failed (HTTP $HTTP_CODE): $RESP_BODY";;
  esac
  [ "$i" -eq 30 ] && die "Timed out waiting for agent '$FINOPS_AGENT_NAME' to become ready."
done

# ---- 5. Upsert the scheduled tasks -----------------------------------------
# Load once for all upserts. A fresh list is fetched again during final verification.
say "Loading existing scheduled tasks"
api GET /api/v1/scheduledtasks
case "$HTTP_CODE" in
  200) printf '%s' "$RESP_BODY" > "$INSTALL_WORK_DIR/scheduled-tasks-before.json";;
  *) die "Could not list scheduled tasks (HTTP $HTTP_CODE): $RESP_BODY";;
esac

python3 "$TASK_RENDERER" install-plan \
  --existing "$INSTALL_WORK_DIR/scheduled-tasks-before.json" \
  --output-dir "$INSTALL_WORK_DIR" || \
  die "Could not build the scheduled-task install plan."

while IFS=$'\x1f' read -r retired_id retired_name; do
  [ -n "$retired_id" ] || continue
  say "Retiring merged scheduled task '$retired_name'"
  api DELETE "/api/v1/scheduledtasks/${retired_id}"
  case "$HTTP_CODE" in
    200|204) ok "Retired duplicate scheduled task: $retired_name";;
    *) die "Retired task delete failed (HTTP $HTTP_CODE): $RESP_BODY";;
  esac
done < "$INSTALL_WORK_DIR/retired-plan.tsv"

# upsert_task BODY NAME AGENT CRON ID CURRENT_AGENT STATUS
# Task state: new tasks start Paused unless ENABLE_TASKS=1, so a fresh install spends no
# active flow until someone opts in. Existing tasks keep their Active/Paused state across
# re-runs; ENABLE_TASKS=1 resumes the selected tasks that are paused.
TASK_SUMMARY=()
is_paused() { case "$1" in paused|Paused|PAUSED) return 0;; *) return 1;; esac; }
set_task_state() {  # set_task_state ID pause|resume NAME
  api POST "/api/v1/scheduledtasks/$1/$2"
  case "$HTTP_CODE" in
    200|204) ;;
    *) die "Could not $2 scheduled task '$3' (HTTP $HTTP_CODE): $RESP_BODY";;
  esac
}
# A task the installer just created is Active until it is paused. "Created Paused" must not
# fail open: retry the pause, and if it still fails delete the task so the failure leaves
# nothing that runs unattended (a re-run then creates it again, paused).
pause_new_task() {  # pause_new_task ID NAME
  local attempt pause_code pause_body
  for attempt in 1 2 3; do
    API_SOFT_FAIL=1 api POST "/api/v1/scheduledtasks/$1/pause"
    case "$HTTP_CODE" in
      200|204) return 0;;
    esac
    [ "$attempt" -eq 3 ] || sleep "$API_RETRY_SECONDS"
  done
  pause_code="$HTTP_CODE"
  pause_body="$RESP_BODY"
  API_SOFT_FAIL=1 api DELETE "/api/v1/scheduledtasks/$1"
  case "$HTTP_CODE" in
    200|204) die "Could not pause the new scheduled task '$2' after 3 attempts (HTTP $pause_code: $pause_body). The task was removed again so nothing runs unattended; re-run the installer to create it.";;
    *) die "Could not pause the new scheduled task '$2' (HTTP $pause_code) and could not remove it either (HTTP $HTTP_CODE: $RESP_BODY). Task '$2' (id $1) is ACTIVE and will run on its schedule: pause or delete it now in the SRE Agent portal under Scheduled tasks.";;
  esac
}
upsert_task() {
  local body="$1" name="$2" payload_agent="$3" cron="$4"
  local task_id="$5" current_agent="$6" current_status="$7"
  local state="Active"
  [ "$payload_agent" = "$TASK_AGENT_NAME" ] || \
    die "Rendered task '$name' targets unexpected agent '$payload_agent'."

  # The v1 scheduled-task PUT contract cannot change Agent. Replace once when the
  # target differs; later installer runs return to ordinary in-place updates.
  if [ -n "$task_id" ] && [ "$current_agent" != "$TASK_AGENT_NAME" ]; then
    warn "Replacing scheduled task '$name' to change agent '$current_agent' -> '$TASK_AGENT_NAME'"
    api DELETE "/api/v1/scheduledtasks/${task_id}"
    case "$HTTP_CODE" in
      200|204) task_id=""; [ -n "$current_status" ] || current_status="Active";;
      *) die "Task replacement delete failed (HTTP $HTTP_CODE): $RESP_BODY";;
    esac
  fi

  if [ -n "$task_id" ]; then
    api PUT "/api/v1/scheduledtasks/${task_id}" "$body"
    case "$HTTP_CODE" in
      200|201|204) ;;
      *) die "Task update failed (HTTP $HTTP_CODE): $RESP_BODY";;
    esac
    if is_paused "$current_status"; then
      if [ "$ENABLE_TASKS" = "1" ]; then
        set_task_state "$task_id" resume "$name"
      else
        state="Paused"
      fi
    fi
    ok "Scheduled task updated ($state): $name ($task_id)"
  else
    api POST /api/v1/scheduledtasks "$body"
    case "$HTTP_CODE" in
      200|201) ;;
      *) die "Task create failed (HTTP $HTTP_CODE): $RESP_BODY";;
    esac
    local created_id
    created_id="$(printf '%s' "$RESP_BODY" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("taskId",""))' 2>/dev/null || true)"
    # Brand-new tasks follow ENABLE_TASKS; a replaced task keeps its previous state.
    if [ "$ENABLE_TASKS" != "1" ] && { [ -z "$current_status" ] || is_paused "$current_status"; }; then
      [ -n "$created_id" ] || die "Task '$name' was created but the service returned no taskId, so the installer cannot pause or remove it. Task '$name' is ACTIVE and will run on its schedule: pause or delete it now in the SRE Agent portal under Scheduled tasks."
      pause_new_task "$created_id" "$name"
      state="Paused"
    fi
    ok "Scheduled task created ($state): $name"
  fi
  TASK_SUMMARY+=("$name"$'\t'"$cron"$'\t'"$state")
}

task_index=0
while IFS=$'\x1f' read -r body_name name payload_agent cron task_id current_agent current_status; do
  [ -n "$body_name" ] || continue
  task_index=$((task_index + 1))
  task_body="$INSTALL_WORK_DIR/$body_name"
  say "Upserting scheduled task '$name'"
  upsert_task "$task_body" "$name" "$payload_agent" "$cron" \
    "$task_id" "$current_agent" "$current_status"
done < "$INSTALL_WORK_DIR/task-plan.tsv"
EXPECTED_TASK_COUNT="$(tr -dc '0-9' < "$INSTALL_WORK_DIR/task-count.txt")"
[ -n "$EXPECTED_TASK_COUNT" ] && [ "$task_index" -eq "$EXPECTED_TASK_COUNT" ] || \
  die "Canonical task renderer produced $task_index tasks; expected ${EXPECTED_TASK_COUNT:-?}."

LIVE_REPORT_NAMES=()
while IFS= read -r report_name; do
  [ -n "$report_name" ] && LIVE_REPORT_NAMES+=("$report_name")
done < "$INSTALL_WORK_DIR/reports.txt"

# ---- 6. Verify --------------------------------------------------------------
say "Verifying"
api GET /api/v2/plugins/installations; resp="$RESP_BODY"
printf '%s' "$resp" | grep -qi "$PLUGIN_NAME" && ok "plugin installation present" || warn "plugin not visible yet (install may still be finishing)"
api GET "/api/v2/extendedAgent/agents/${FINOPS_AGENT_NAME}"; resp="$RESP_BODY"
case "$HTTP_CODE" in
  200) printf '%s' "$resp" | grep -qi "\"name\"[[:space:]]*:[[:space:]]*\"${FINOPS_AGENT_NAME}\"" \
         && ok "agent present: $FINOPS_AGENT_NAME" || warn "agent response did not contain expected name";;
  *) warn "agent not visible (HTTP $HTTP_CODE)";;
esac
api GET /api/v1/scheduledtasks
case "$HTTP_CODE" in
  200) printf '%s' "$RESP_BODY" > "$INSTALL_WORK_DIR/scheduled-tasks-after.json";;
  *) die "Could not verify scheduled tasks (HTTP $HTTP_CODE): $RESP_BODY";;
esac
python3 "$TASK_RENDERER" verify-install \
  --existing "$INSTALL_WORK_DIR/scheduled-tasks-after.json" \
  --expected "$INSTALL_WORK_DIR/expected-tasks.json" || \
  die "Scheduled-task verification failed."
ok "all $EXPECTED_TASK_COUNT selected scheduled task(s) verified on $TASK_AGENT_NAME"

say "Done — FinOps pack installed via the agent API."
printf '  • Package: 16 skills, 1 agent, %s task(s) (TASK_IDS=%s), %s Live Report(s)\n' "$EXPECTED_TASK_COUNT" "$TASK_IDS" "$(grep -c . "$INSTALL_WORK_DIR/reports.txt" || true)"
if [ "$PLUGIN_SOURCE" = "direct" ]; then
  plugin_origin="direct install https://github.com/$REPO_SLUG/$PLUGIN_PATH (auto-update $AUTO_UPDATE_LABEL)"
else
  plugin_origin="marketplace $MARKETPLACE_NAME -> $REPO_SLUG"
fi
printf '  • Skills : finops-cost-anomaly-detection, finops-rightsizing-advisor, finops-waste-finder, finops-commitment-advisor, finops-kpi-scorecard, finops-cost-allocation, finops-budget-governance, finops-budget-editor, finops-cost-optimization-report, finops-for-ai, finops-sre-agent, finops-carbon-optimization, finops-cost-vs-reliability, finops-cost-estimator, finops-managed-scope, finops-report-renderer (from %s)\n' "$plugin_origin"
printf '  • Agent  : "%s" (standalone, autonomous, read-only; task target: "%s")\n' "$FINOPS_AGENT_NAME" "$TASK_AGENT_NAME"
printf '  • Budget planning: advisory proposals may include a human-run script; the agent and installer execute no budget writes and add no budget-write RBAC\n'
printf '  • Tasks  :\n'
paused_count=0
for task_entry in "${TASK_SUMMARY[@]}"; do
  IFS=$'\t' read -r task_name task_cron task_state <<< "$task_entry"
  printf '      - "%s" (%s) [%s]\n' "$task_name" "$task_cron" "$task_state"
  [ "$task_state" = "Paused" ] && paused_count=$((paused_count + 1))
done
if [ "$paused_count" -gt 0 ]; then
  printf '    %s task(s) are Paused and will not run or spend active flow until enabled.\n' "$paused_count"
  printf '    Enable them in the SRE Agent portal (Scheduled tasks > Resume), or re-run with ENABLE_TASKS=1\n'
  printf '    (combine with TASK_IDS=<ids> to enable only some).\n'
fi
printf '  • Live Reports:\n'
for report_name in "${LIVE_REPORT_NAMES[@]}"; do
  printf '      - "%s"\n' "$report_name"
done
printf '    (appear in Operations Hub > Live Reports when enabled on the agent)\n'
