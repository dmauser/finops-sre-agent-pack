"""FinOps waste finder — pure, offline, deterministic.

Finds orphaned, idle, and stale Azure resources that keep billing (or cluttering) after the
workload they served is gone, from raw read-only Azure Resource Graph rows. It deliberately does
NOT repeat what `finops-rightsizing-advisor` already covers (unattached disks, stopped VMs, empty
App Service plans, idle Container Apps, Advisor cost recommendations), so the two can be summed.

Rules (resource type -> finding kind):
  public IP          no ipConfiguration and no natGateway                         orphan
  NAT gateway        no subnets                                                     orphan
  private endpoint   every connection Disconnected/Rejected                         orphan
  load balancer      Standard/Gateway SKU with no backend pool members              idle
  application gw     running, every backend pool empty                              idle
  VPN/ER gateway     no connection references it and no point-to-site pool          idle
  snapshot           older than `snapshot_age_days`                                 stale
  network interface  not attached to a VM / private endpoint / private link svc     hygiene
  Log Analytics      PerGB2018 at >= commitment-tier volume, or long retention     review

  storage account    Hot blob capacity with low read activity -> Cool/Cold/Archive    review
                     no lifecycle management policy / no last-access-time tracking  review
                     GRS/GZRS family on a non-production env tag                    review
                     large share of soft-deleted / previous-version capacity        review

Savings: orphan/idle/stale findings save their full monthly cost when known (unknown cost is
kept and sorted last); hygiene saves nothing (clutter / IP exhaustion); review claims nothing.
Storage tiering reviews carry a separate, assumption-labelled estimate in
`finding["storage"]["netMonthlySavings"]` (only when caller-supplied prices cover both the capacity
delta and the read cost), summed in `headline.storage_tiering_monthly_savings`; it is never added
to `potential_monthly_savings`.
"""

from datetime import date, datetime

_ORPHAN, _IDLE, _STALE, _HYGIENE, _REVIEW = "orphan", "idle", "stale", "hygiene", "review"
_DEAD_PE_STATES = {"disconnected", "rejected"}
_LA_COMMITMENT_TIER_GB = 100.0
_LA_FREE_RETENTION_DAYS = 90


def _text(value):
    return str(value or "").strip()


def _norm_id(value):
    return _text(value).rstrip("/").casefold()


def _props(row):
    props = row.get("properties") if isinstance(row, dict) else None
    return props if isinstance(props, dict) else {}


def _num(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if result != result or result in (float("inf"), float("-inf")):
        return None
    return result


def _sku(row):
    sku = row.get("sku") or _props(row).get("sku")
    if isinstance(sku, dict):
        return _text(sku.get("name") or sku.get("tier"))
    return _text(sku)


def _parse_date(value):
    text = _text(value)
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None


def _in_boundary(rid, managed):
    if managed is None:
        return True
    norm = _norm_id(rid)
    return any(norm == m or norm.startswith(m + "/") for m in managed)


def _ref_id(value):
    return _norm_id(value.get("id")) if isinstance(value, dict) else ""


def _public_ip(row, _ctx):
    p = _props(row)
    if p.get("ipConfiguration") or p.get("natGateway"):
        return None
    evidence = ["No ipConfiguration or NAT gateway association."]
    if _sku(row).casefold() == "basic":
        evidence.append("Basic SKU public IPs are retired; migrate or delete.")
    return _ORPHAN, "Unassociated public IP address", "Delete the public IP (release it).", evidence


def _nat_gateway(row, _ctx):
    if _props(row).get("subnets"):
        return None
    return (_ORPHAN, "NAT gateway attached to no subnet",
            "Delete the NAT gateway or attach it to the subnet that needs outbound access.",
            ["properties.subnets is empty; NAT gateway bills hourly regardless."])


def _private_endpoint(row, _ctx):
    p = _props(row)
    conns = list(p.get("privateLinkServiceConnections") or []) + list(
        p.get("manualPrivateLinkServiceConnections") or [])
    if not conns:
        return None
    states = []
    for c in conns:
        state = ((c.get("properties") or {}).get("privateLinkServiceConnectionState") or {})
        states.append(_text(state.get("status")).casefold())
    if not states or not all(s in _DEAD_PE_STATES for s in states):
        return None
    return (_ORPHAN, "Private endpoint whose target connection is disconnected or rejected",
            "Delete the private endpoint (and its NIC/DNS record) or re-approve the connection.",
            [f"Connection status: {', '.join(sorted(set(states)))}."])


def _pool_empty(pool):
    pp = pool.get("properties") or {}
    return not (pp.get("backendIPConfigurations") or pp.get("loadBalancerBackendAddresses")
                or pp.get("backendAddresses"))


def _load_balancer(row, _ctx):
    if _sku(row).casefold() == "basic":
        return None
    pools = _props(row).get("backendAddressPools") or []
    if pools and not all(_pool_empty(pool) for pool in pools):
        return None
    detail = "no backend pools" if not pools else "every backend pool is empty"
    return (_IDLE, f"Standard load balancer with {detail}",
            "Delete the load balancer if no longer needed (rules and data processing still bill).",
            [f"{len(pools)} backend pool(s), 0 members."])


def _app_gateway(row, _ctx):
    p = _props(row)
    if _text(p.get("operationalState")).casefold() == "stopped":
        return None
    pools = p.get("backendAddressPools") or []
    if pools and not all(_pool_empty(pool) for pool in pools):
        return None
    return (_IDLE, "Application gateway with no backend targets",
            "Stop or delete the application gateway; it bills per hour while running.",
            [f"{len(pools)} backend pool(s), 0 targets; operationalState "
             f"{_text(p.get('operationalState')) or 'unknown'}."])


def _vnet_gateway(row, ctx):
    if not ctx["connections_seen"]:
        return None
    p = _props(row)
    if _norm_id(row.get("id")) in ctx["connected_gateways"]:
        return None
    vpn_client = p.get("vpnClientConfiguration") or {}
    if ((vpn_client.get("vpnClientAddressPool") or {}).get("addressPrefixes")):
        return None
    gw_type = _text(p.get("gatewayType")) or "Virtual network"
    return (_IDLE, f"{gw_type} gateway with no connections",
            "Delete the gateway if the site-to-site / ExpressRoute link is decommissioned.",
            ["No microsoft.network/connections resource references this gateway and no "
             "point-to-site address pool is configured."])


def _snapshot(row, ctx):
    created = _parse_date(_props(row).get("timeCreated"))
    if created is None:
        return None
    age = (ctx["as_of"] - created).days
    if age < ctx["snapshot_age_days"]:
        return None
    size = _num(_props(row).get("diskSizeGB"))
    evidence = [f"Created {created.isoformat()} ({age} days ago)."]
    if size is not None:
        evidence.append(f"{size:g} GB.")
    return (_STALE, f"Snapshot older than {ctx['snapshot_age_days']} days",
            "Delete if not required by a backup/retention policy; otherwise move to "
            "Standard_LRS incremental snapshots or Azure Backup.", evidence)


def _nic(row, _ctx):
    p = _props(row)
    if p.get("virtualMachine") or p.get("privateEndpoint") or p.get("privateLinkService"):
        return None
    if _text(p.get("nicType")).casefold() == "elastic" and p.get("hostedWorkloads"):
        return None
    return (_HYGIENE, "Network interface attached to nothing",
            "Delete the NIC to free its private IP and reduce clutter (no direct cost).",
            ["No virtualMachine, privateEndpoint, or privateLinkService association."])


def _log_analytics(row, ctx):
    p = _props(row)
    sku = _text((p.get("sku") or {}).get("name") if isinstance(p.get("sku"), dict) else "")
    retention = _num(p.get("retentionInDays"))
    ingestion = ctx["ingestion"].get(_norm_id(row.get("id")))
    reasons, actions, evidence = [], [], []
    if sku.casefold() == "pergb2018" and ingestion is not None and \
            ingestion >= ctx["la_commitment_gb_per_day"]:
        reasons.append("pay-as-you-go ingestion at commitment-tier volume")
        actions.append(f"Evaluate a {int(ctx['la_commitment_gb_per_day'])} GB/day+ commitment tier")
        evidence.append(f"PerGB2018 SKU ingesting {ingestion:.1f} GB/day on average.")
    if retention is not None and retention > _LA_FREE_RETENTION_DAYS:
        reasons.append("interactive retention above 90 days")
        actions.append("Move older data to long-term (archive) retention or lower interactive "
                       "retention per table")
        evidence.append(f"retentionInDays={retention:g}.")
    if not reasons:
        return None
    return (_REVIEW, "Log Analytics workspace: " + "; ".join(reasons),
            "; ".join(actions) + ".", evidence)


_GIB = 1024 ** 3
_DAYS_PER_MONTH = 30.0
# Minimum retention before a prorated early-deletion charge (GPv2 accounts), per
# https://learn.microsoft.com/azure/storage/blobs/access-tiers-overview
_TIER_MIN_DAYS = {"Cool": 30, "Cold": 90, "Archive": 180}
_TIERABLE_KINDS = {"storagev2", "blobstorage"}
_LIFECYCLE_KINDS = {"storagev2", "blobstorage", "blockblobstorage"}
_ARCHIVE_SKUS = {"standard_lrs", "standard_grs", "standard_ragrs"}
_GEO_SKUS = {"standard_grs", "standard_ragrs", "standard_gzrs", "standard_ragzrs"}
_ZONE_SKUS = {"standard_zrs", "standard_gzrs", "standard_ragzrs"}
_ENV_TAG_KEYS = ("environment", "env", "stage")
NONPROD_ENV_VALUES = ("dev", "development", "test", "testing", "qa", "uat", "sandbox", "sbx",
                      "nonprod", "non-prod", "non-production", "poc", "lab", "demo")


def _tier_name(value):
    text = _text(value).casefold()
    return {"hot": "Hot", "cool": "Cool", "cold": "Cold", "archive": "Archive"}.get(text)


def _tier_map(value):
    out = {}
    for k, v in (value or {}).items() if isinstance(value, dict) else ():
        tier, num = _tier_name(k), _num(v)
        if tier and num is not None and num >= 0:
            out[tier] = out.get(tier, 0.0) + num
    return out


def _env_value(row):
    tags = row.get("tags") if isinstance(row.get("tags"), dict) else {}
    lowered = {_text(k).casefold(): _text(v).casefold() for k, v in tags.items()}
    for key in _ENV_TAG_KEYS:
        if lowered.get(key):
            return lowered[key]
    return ""


def _pick_tier(read_ratio, ingress_ratio, sku, s):
    if read_ratio is None or read_ratio > s["cool_max_read_ratio"]:
        return None
    churny = ingress_ratio is not None and ingress_ratio > s["max_rewrite_ratio"]
    if churny:
        return "Cool"
    if read_ratio <= s["archive_max_read_ratio"] and sku in _ARCHIVE_SKUS:
        return "Archive"
    if read_ratio <= s["cold_max_read_ratio"]:
        return "Cold"
    return "Cool"


def _storage_tiering(row, m, s):
    p = _props(row)
    sku = _sku(row).casefold()
    if _text(row.get("kind")).casefold() not in _TIERABLE_KINDS or sku.startswith("premium"):
        return None
    if _text(p.get("accessTier")).casefold() == "smart":
        return None
    hot_bytes = _tier_map(m.get("blobCapacityByTierBytes")).get("Hot")
    if hot_bytes is None:
        return None
    hot_gb = hot_bytes / _GIB
    if hot_gb < s["min_hot_gb"]:
        return None
    window = _num(m.get("windowDays"))
    egress = _num(m.get("egressBytes"))
    if not window or window <= 0 or egress is None or egress < 0:
        return None
    scale = _DAYS_PER_MONTH / window
    read_gb_month = egress / _GIB * scale
    read_ratio = read_gb_month / hot_gb
    ingress = _num(m.get("ingressBytes"))
    ingress_ratio = None if ingress is None or ingress < 0 else ingress / _GIB * scale / hot_gb
    tx = _num(m.get("transactions"))
    tx_per_gb = None if tx is None or tx < 0 else tx * scale / hot_gb
    if tx_per_gb is not None and tx_per_gb > s["max_transactions_per_gb_month"]:
        return None
    target = _pick_tier(read_ratio, ingress_ratio, sku, s)
    if target is None:
        return None

    prices = dict(s["prices"])
    prices.update(m.get("prices") or {})
    capacity = _tier_map(prices.get("capacityPerGBMonth"))
    reads = _tier_map(prices.get("readPerGB"))
    capacity_savings = retrieval_cost = net = None
    if "Hot" in capacity and target in capacity:
        capacity_savings = hot_gb * (capacity["Hot"] - capacity[target])
    if target in reads:
        retrieval_cost = read_gb_month * reads[target]
    if capacity_savings is not None and retrieval_cost is not None:
        net = capacity_savings - retrieval_cost

    evidence = [
        f"Hot blob capacity {hot_gb:,.1f} GiB (BlobCapacity, Tier=Hot).",
        f"Egress {read_gb_month:,.1f} GiB/month over a {window:g}-day window "
        f"({read_ratio:.1%} of Hot capacity; Egress includes non-billable in-Azure reads).",
    ]
    if tx_per_gb is not None:
        evidence.append(f"Transactions {tx_per_gb:,.1f} per GiB-month.")
    if ingress_ratio is not None and ingress_ratio > s["max_rewrite_ratio"]:
        evidence.append(f"Ingress {ingress_ratio:.1%} of Hot capacity per month: data is rewritten "
                        "often, so only Cool is suggested (early-deletion risk).")
    evidence.append(f"{target} minimum retention {_TIER_MIN_DAYS[target]} days: deleting, "
                    "overwriting, or re-tiering earlier incurs a prorated early-deletion charge.")
    if target == "Archive":
        evidence.append("Archive is offline: reads need rehydration (hours, extra cost); "
                        "not supported on ZRS/GZRS/RA-GZRS.")
    if capacity_savings is None:
        evidence.append("Capacity savings unknown: supply Hot and target capacity prices.")
    if retrieval_cost is None:
        evidence.append(f"Read cost unknown: supply readPerGB for {target}; net savings not "
                        "estimated.")
    evidence.append("One-time tier-change write operations are not included.")

    action = (f"Move infrequently read data to {target} with a lifecycle rule "
              "(daysAfterLastAccessTimeGreaterThan with access tracking, or "
              "daysAfterModificationGreaterThan); validate per container before changing tiers.")
    if sku in _ZONE_SKUS:
        action += " Smart tier (zone-redundant GPv2) automates Hot/Cool/Cold with no early-deletion fee."
    extra = {
        "category": "storage-tiering",
        "currentTier": "Hot",
        "recommendedTier": target,
        "hotCapacityGB": round(hot_gb, 2),
        "readGBPerMonth": round(read_gb_month, 2),
        "readRatio": round(read_ratio, 4),
        "minRetentionDays": _TIER_MIN_DAYS[target],
        "capacitySavings": None if capacity_savings is None else round(capacity_savings, 2),
        "retrievalCost": None if retrieval_cost is None else round(retrieval_cost, 2),
        "netMonthlySavings": None if net is None else round(net, 2),
    }
    if net is not None and net <= 0:
        return None
    return (_REVIEW, f"Storage account: Hot blob data rarely read; {target} tier candidate",
            action, evidence, extra)


def _storage_lifecycle(row, m):
    kind = _text(row.get("kind")).casefold()
    if kind not in _LIFECYCLE_KINDS or "managementPolicy" not in m:
        return None
    policy = m.get("managementPolicy")
    rules = []
    if isinstance(policy, dict):
        inner = policy.get("policy") or (policy.get("properties") or {}).get("policy") or policy
        rules = [r for r in (inner.get("rules") or []) if isinstance(r, dict)
                 and r.get("enabled", True) is not False]
    tracking = m.get("lastAccessTimeTracking")
    reasons, evidence = [], []
    if not rules:
        reasons.append("no lifecycle management policy")
        evidence.append("No enabled rule in Microsoft.Storage/storageAccounts/managementPolicies.")
    if tracking is False:
        reasons.append("last-access-time tracking off")
        evidence.append("blobServices lastAccessTimeTrackingPolicy.enable is false.")
    if not reasons:
        return None
    action = ("Add a lifecycle rule that tiers (Cool at 30d, Cold at 90d, Archive at 180d where "
              "suitable) and deletes expired data, previous versions, and snapshots")
    if tracking is False:
        action += "; enable last-access-time tracking to tier on daysAfterLastAccessTimeGreaterThan"
    if kind == "blockblobstorage":
        evidence.append("Premium block blob accounts support lifecycle delete only, not tiering.")
    return (_REVIEW, "Storage account: " + "; ".join(reasons), action + ".", evidence,
            {"category": "storage-lifecycle",
             "lifecyclePolicyRules": len(rules),
             "lastAccessTimeTracking": tracking if isinstance(tracking, bool) else None})


def _storage_redundancy(row, s):
    sku = _sku(row).casefold()
    if sku not in _GEO_SKUS:
        return None
    env = _env_value(row)
    if env not in s["nonprod_env_values"]:
        return None
    target = "ZRS" if "gzrs" in sku else "LRS or ZRS"
    return (_REVIEW, f"Storage account: geo-redundant ({_sku(row)}) on non-production",
            f"Review whether {target} meets this environment's recovery needs; this is a "
            "reliability trade-off for the owner to decide.",
            [f"Environment tag '{env}'; geo-replication roughly doubles capacity cost and adds "
             "geo-replication data transfer.",
             "Never downgrade production redundancy on cost grounds alone."],
            {"category": "storage-redundancy", "currentRedundancy": _sku(row),
             "environment": env})


def _storage_retention(m, s):
    noncurrent, total = _num(m.get("noncurrentBytes")), _num(m.get("totalBlobBytes"))
    if noncurrent is None or not total or total <= 0 or noncurrent < 0:
        return None
    share = noncurrent / total
    gb = noncurrent / _GIB
    if share < s["min_noncurrent_share"] or gb < s["min_hot_gb"]:
        return None
    evidence = [f"Soft-deleted / previous-version / snapshot data {gb:,.1f} GiB "
                f"({share:.0%} of blob capacity)."]
    days = _num(m.get("deleteRetentionDays"))
    if days is not None:
        evidence.append(f"Blob soft-delete retention {days:g} days.")
    if m.get("versioningEnabled") is True:
        evidence.append("Blob versioning is enabled.")
    return (_REVIEW, "Storage account: noncurrent blob data accumulating",
            "Add lifecycle rules for previous versions/snapshots (tier or delete after N days) "
            "and right-size the soft-delete retention to the recovery requirement.",
            evidence,
            {"category": "storage-retention", "noncurrentGB": round(gb, 2),
             "noncurrentShare": round(share, 4)})


def _storage_account(row, ctx):
    s = ctx["storage"]
    m = s["metrics"].get(_norm_id(row.get("id")))
    hits = []
    if m is not None:
        hits += [_storage_tiering(row, m, s), _storage_lifecycle(row, m),
                 _storage_retention(m, s)]
    hits.append(_storage_redundancy(row, s))
    return [h for h in hits if h is not None]


_RULES = {
    "microsoft.network/publicipaddresses": _public_ip,
    "microsoft.network/natgateways": _nat_gateway,
    "microsoft.network/privateendpoints": _private_endpoint,
    "microsoft.network/loadbalancers": _load_balancer,
    "microsoft.network/applicationgateways": _app_gateway,
    "microsoft.network/virtualnetworkgateways": _vnet_gateway,
    "microsoft.compute/snapshots": _snapshot,
    "microsoft.network/networkinterfaces": _nic,
    "microsoft.operationalinsights/workspaces": _log_analytics,
    "microsoft.storage/storageaccounts": _storage_account,
}
SUPPORTED_TYPES = tuple(sorted(_RULES))


def find_waste(resources, *, costs=None, ingestion_gb_per_day=None, managed_scopes=None,
               currency=None, as_of=None, snapshot_age_days=90,
               la_commitment_gb_per_day=_LA_COMMITMENT_TIER_GB, min_monthly_savings=0.0,
               connections_queried=False, storage_metrics=None, storage_prices=None,
               storage_min_hot_gb=100.0, storage_cool_max_read_ratio=0.10,
               storage_cold_max_read_ratio=0.02, storage_archive_max_read_ratio=0.001,
               storage_max_rewrite_ratio=0.10, storage_max_transactions_per_gb_month=1000.0,
               storage_min_noncurrent_share=0.25, nonprod_env_values=NONPROD_ENV_VALUES):
    """Classify raw Resource Graph rows into waste findings.

    resources            ARG rows with id, type, sku, properties (include
                         microsoft.network/connections rows so gateways can be checked)
    connections_queried  True when the Resource Graph query included microsoft.network/connections,
                         so zero connection rows means no gateway has a connection
    costs                {resourceId: monthly cost} from prepared UsageDetails (case-insensitive)
    ingestion_gb_per_day {workspaceId: average billable GB/day} for Log Analytics workspaces
    managed_scopes       effective ARM scopes; rows outside are dropped defensively
    storage_metrics      {storageAccountId: {...}} already-fetched, read-only inputs per account:
                         blobCapacityByTierBytes {Hot/Cool/Cold/Archive: bytes} (BlobCapacity avg
                         split by Tier), egressBytes / ingressBytes / transactions (window totals),
                         windowDays, managementPolicy (dict, or None when absent; omit the key
                         when not queried), lastAccessTimeTracking (bool), noncurrentBytes and
                         totalBlobBytes (blob inventory / Storage Discovery), deleteRetentionDays,
                         versioningEnabled, optional per-account `prices` override
    storage_prices       {"capacityPerGBMonth": {tier: price}, "readPerGB": {tier: price}} in the
                         report currency for the account's region/redundancy; never defaulted
    """

    today = as_of or date.today()
    managed = None if managed_scopes is None else [
        _norm_id(s) for s in managed_scopes if _text(s)]
    # Entries that differ only by casing are one resource: add them, never keep just the last.
    cost_map = {}
    for k, v in (costs or {}).items():
        key, value = _norm_id(k), _num(v)
        if value is not None and cost_map.get(key) is not None:
            value += cost_map[key]
        cost_map[key] = value if value is not None else cost_map.get(key)
    rows = [r for r in resources or [] if isinstance(r, dict) and _text(r.get("id"))]

    connected, connections_seen = set(), bool(connections_queried)
    for r in rows:
        if _text(r.get("type")).casefold() == "microsoft.network/connections":
            connections_seen = True
            p = _props(r)
            for key in ("virtualNetworkGateway1", "virtualNetworkGateway2"):
                if _ref_id(p.get(key)):
                    connected.add(_ref_id(p.get(key)))

    ctx = {
        "as_of": today,
        "snapshot_age_days": snapshot_age_days,
        "connected_gateways": connected,
        "connections_seen": connections_seen,
        "ingestion": {_norm_id(k): _num(v) for k, v in (ingestion_gb_per_day or {}).items()},
        "la_commitment_gb_per_day": la_commitment_gb_per_day,
        "storage": {
            "metrics": {_norm_id(k): v for k, v in (storage_metrics or {}).items()
                        if isinstance(v, dict)},
            "prices": storage_prices if isinstance(storage_prices, dict) else {},
            "min_hot_gb": storage_min_hot_gb,
            "cool_max_read_ratio": storage_cool_max_read_ratio,
            "cold_max_read_ratio": storage_cold_max_read_ratio,
            "archive_max_read_ratio": storage_archive_max_read_ratio,
            "max_rewrite_ratio": storage_max_rewrite_ratio,
            "max_transactions_per_gb_month": storage_max_transactions_per_gb_month,
            "min_noncurrent_share": storage_min_noncurrent_share,
            "nonprod_env_values": {_text(v).casefold() for v in nonprod_env_values or ()},
        },
    }

    findings, excluded, seen = [], 0, set()
    for r in rows:
        rid = _text(r.get("id"))
        key = _norm_id(rid)
        if key in seen:
            continue
        seen.add(key)
        if not _in_boundary(rid, managed):
            excluded += 1
            continue
        rule = _RULES.get(_text(r.get("type")).casefold())
        if rule is None:
            continue
        hit = rule(r, ctx)
        if hit is None:
            continue
        monthly = cost_map.get(key)
        for item in hit if isinstance(hit, list) else [hit]:
            kind, reason, action, evidence = item[:4]
            if kind in (_ORPHAN, _IDLE, _STALE):
                savings = monthly
            elif kind == _HYGIENE:
                savings = 0.0
            else:
                savings = None
            if savings is not None and kind != _HYGIENE and savings < min_monthly_savings:
                continue
            finding = {
                "resourceId": rid,
                "resourceType": _text(r.get("type")).casefold(),
                "kind": kind,
                "reason": reason,
                "recommendedAction": action,
                "monthlyCost": round(monthly, 2) if monthly is not None else None,
                "estMonthlySavings": round(savings, 2) if savings is not None else None,
                "evidence": evidence,
                "tags": r.get("tags") if isinstance(r.get("tags"), dict) else {},
            }
            if len(item) > 4:
                finding["storage"] = item[4]
            findings.append(finding)

    findings.sort(key=lambda f: (f["estMonthlySavings"] is None,
                                 -(f["estMonthlySavings"] or 0.0),
                                 f["kind"], f["resourceId"].casefold(),
                                 (f.get("storage") or {}).get("category", "")))

    by_kind = {}
    for f in findings:
        by_kind[f["kind"]] = by_kind.get(f["kind"], 0) + 1
    actionable = [f for f in findings if f["kind"] in (_ORPHAN, _IDLE, _STALE)]
    warnings = []
    if excluded:
        warnings.append(f"{excluded} resource(s) outside the managed boundary were excluded")
    unknown = sum(1 for f in actionable if f["estMonthlySavings"] is None)
    if unknown:
        warnings.append(f"{unknown} actionable finding(s) have no cost data; savings are understated")
    if any(_text(r.get("type")).casefold() == "microsoft.network/virtualnetworkgateways"
           for r in rows) and not connections_seen:
        warnings.append("Gateway rule skipped: include microsoft.network/connections in the "
                        "Resource Graph query to evaluate VPN/ExpressRoute gateways")

    storage_ids = {_norm_id(r.get("id")) for r in rows if _text(r.get("type")).casefold()
                   == "microsoft.storage/storageaccounts" and _in_boundary(r.get("id"), managed)}
    missing = len(storage_ids - set(ctx["storage"]["metrics"]))
    if missing:
        warnings.append(f"{missing} storage account(s) had no storage_metrics; only the "
                        "redundancy review ran for them")
    tiering = [f["storage"] for f in findings
               if (f.get("storage") or {}).get("category") == "storage-tiering"]
    if any(t["netMonthlySavings"] is None for t in tiering):
        warnings.append("Storage tiering savings unknown for some accounts: supply "
                        "storage_prices capacityPerGBMonth and readPerGB")

    return {
        "as_of": today.isoformat(),
        "currency": currency,
        "headline": {
            "finding_count": len(findings),
            "actionable_count": len(actionable),
            "potential_monthly_savings": round(sum(
                f["estMonthlySavings"] or 0.0 for f in actionable), 2),
            "unknown_cost_count": unknown,
            "by_kind": dict(sorted(by_kind.items())),
            "storage_review_count": sum(1 for f in findings if "storage" in f),
            "storage_tiering_monthly_savings": round(sum(
                t["netMonthlySavings"] or 0.0 for t in tiering), 2),
            "storage_tiering_unknown_count": sum(
                1 for t in tiering if t["netMonthlySavings"] is None),
        },
        "findings": findings,
        "warnings": warnings,
    }
