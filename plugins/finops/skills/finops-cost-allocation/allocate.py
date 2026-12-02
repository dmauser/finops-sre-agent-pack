"""FinOps cost-allocation (showback) — pure, offline, deterministic (no Azure calls).

Given per-resource monthly cost (from Consumption UsageDetails) and per-resource tags
(from Resource Graph), attribute every dollar to an owner dimension and — the governance win —
surface the spend that **has no owner**, plus an inventory of the tags you actually use and how
they measure up against a recommended ownership taxonomy.

The skill is deliberately **tag-generic**: it groups by whatever tag keys exist in your data (a
tag inventory), and treats `team / env / service / costCenter / app / owner` as a *recommended*
set to report coverage against — not a hard-coded filter that defines "tagged".

Design decisions (see SKILL.md):
  * Shared / untaggable cost is NEVER force-allocated. Cost with no value for the requested
    dimension lands in an explicit "unallocated" bucket so the math stays honest and the gap
    is the actionable signal.
  * A resource with **no tags at all** is "untagged" (dimension-independent) and is listed for
    tagging, ranked by cost. (Having *some* tag but not the requested dimension is "unallocated",
    not "untagged".)
  * The **tag inventory** reports every tag key present, with the resource count and cost it
    covers — the "group by the ones we have" view.
  * **Recommended coverage** reports, for each recommended ownership key, whether it is present
    and what share of cost it covers, so gaps become an adopt-these-tags recommendation.
  * Tag values are grouped case-insensitively (trimmed + lower-cased); the most costly raw
    spelling is shown. Values that collapse to the same owner are flagged as tag-hygiene issues
    (e.g. "Prod" vs "production") because they otherwise split one owner's spend.

Input shapes (all keyed/looked-up by resourceId, matched case-insensitively):

    costs   {resourceId: monthly_usd}                     # aggregated from UsageDetails costInUSD
    tags    {resourceId: {"team": "payments", "env": "Prod", ...}}   # from Resource Graph

Output: a single dict (see allocate_costs) — a showback breakdown, an unallocated bucket, a
ranked untagged-resource list, a tag inventory, recommended-coverage, and tag-hygiene flags.
Feed it to a table / Live Report.

Optional extensions (all off by default, so results are unchanged when not used):
  * Tag inheritance (`inherited_tags`): fill a missing dimension tag from the resource group, then
    the subscription — mirroring Azure Cost Management tag inheritance (resource tags win).
  * Shared-cost split (`shared`): remove shared resources from direct allocation and redistribute
    their cost across owner groups (proportional / even / fixed) to show fully-loaded cost.
  * `month_over_month(...)`: per-owner and per-resource variance between two months.
  * `costs_from_rows(...)`: aggregate UsageDetails, Cost Management export, or FOCUS 1.0-1.3 rows
    to the `costs` input, keeping credits / tax / adjustments out (FOCUS ChargeCategory).
  * `marketplace_spend(...)`: Licensing & SaaS view of third-party Marketplace spend by publisher /
    offer / plan, with owner attribution, unowned-spend flags, and month-over-month change.
"""

from collections import defaultdict

# Recommended ownership taxonomy — advisory only. Coverage against this set is reported; it does
# NOT define whether a resource is "tagged" (that is now "has any tag at all").
RECOMMENDED_TAG_KEYS = ("team", "env", "service", "costCenter", "app", "owner")
DEFAULT_DIMENSION = "team"
# Keys that name an accountable owner. `env` is a recommended tag but describes an environment,
# not who pays, so it is never chosen as the showback dimension.
OWNERSHIP_TAG_KEYS = ("team", "owner", "costCenter", "app", "service")


def _key(resource_id) -> str:
    """Case-insensitive resource-id key (ARM ids are case-insensitive)."""
    return str(resource_id or "").strip().lower()


def _norm_val(value) -> str:
    """Normalize a tag value for grouping: trimmed + lower-cased. '' if empty."""
    return str(value or "").strip().lower()


def _tags_ci(tag_map):
    """Return a copy of a resource's tag dict with keys lower-cased for lookup."""
    return {str(k).strip().lower(): v for k, v in (tag_map or {}).items()}


def _lookup_tag(ci_tags, wanted_key):
    """Case-insensitive tag lookup; returns the raw value or None if absent/empty."""
    raw = ci_tags.get(str(wanted_key).strip().lower())
    return raw if _norm_val(raw) else None


def _scope_key(scope_id) -> str:
    """Normalize a scope id (subscription / resource group) for case-insensitive lookup."""
    return _key(scope_id).rstrip("/")


def _parent_scopes(resource_id):
    """Return (resource_group_scope, subscription_scope) keys derived from an ARM resource id."""
    parts = [p for p in _key(resource_id).split("/") if p]
    sub = rg = None
    if len(parts) >= 2 and parts[0] == "subscriptions":
        sub = "/subscriptions/" + parts[1]
        if len(parts) >= 4 and parts[2] == "resourcegroups":
            rg = sub + "/resourcegroups/" + parts[3]
    return rg, sub


def _inherited_value(resource_id, inherited_by_scope, dim):
    """Look up `dim` on the resource group, then the subscription. Returns (raw, source) or (None, None)."""
    rg, sub = _parent_scopes(resource_id)
    for scope, source in ((rg, "resourceGroup"), (sub, "subscription")):
        if scope and scope in inherited_by_scope:
            raw = _lookup_tag(inherited_by_scope[scope], dim)
            if raw is not None:
                return raw, source
    return None, None


SHARED_METHODS = ("proportional", "even", "fixed")


def _is_shared(rid, ci_tags, shared_ids, shared_tag):
    if _key(rid) in shared_ids:
        return True
    if shared_tag:
        key, value = shared_tag
        raw = _lookup_tag(ci_tags, key)
        if raw is not None and (value is None or _norm_val(raw) == value):
            return True
    return False


def _split_shared(shared_total, group_cost, method, weights):
    """Distribute `shared_total` across owner groups. Returns ({norm: shared_usd}, undistributed)."""
    if shared_total == 0 or not group_cost:
        return {}, shared_total
    if method == "proportional":
        basis = {n: max(c, 0.0) for n, c in group_cost.items()}
        if sum(basis.values()) <= 0:
            basis = {n: 1.0 for n in group_cost}
    elif method == "even":
        basis = {n: 1.0 for n in group_cost}
    else:  # fixed
        wanted = {_norm_val(o): float(w) for o, w in (weights or {}).items()
                  if isinstance(w, (int, float)) and w > 0}
        basis = {n: wanted[n] for n in group_cost if n in wanted}
        if not basis:
            return {}, shared_total
    denom = sum(basis.values())
    return {n: shared_total * b / denom for n, b in basis.items()}, 0.0


def allocate_costs(
    costs=None,
    tags=None,
    *,
    dimension: str = DEFAULT_DIMENSION,
    recommended_keys=RECOMMENDED_TAG_KEYS,
    top_n_resources: int = 25,
    inherited_tags=None,
    shared=None,
):
    """Attribute monthly cost to an owner dimension, keeping unallocated spend explicit.

    costs           {resourceId: monthly_usd}
    tags            {resourceId: {tagKey: tagVal}}
    dimension       the ownership tag key to group by (default "team")
    recommended_keys the advisory best-practice ownership keys to report coverage against; this
                    does NOT define "tagged" (a resource is untagged only if it has NO tags)
    top_n_resources cap on how many resources are listed inside the unallocated/untagged details
    inherited_tags  optional {scopeId: {tagKey: tagVal}} for resource groups
                    (/subscriptions/x/resourceGroups/rg) and subscriptions (/subscriptions/x). When a
                    resource lacks the dimension tag, the RG tag is used, then the subscription tag
                    (Azure Cost Management tag-inheritance semantics; resource tags always win).
                    Inheritance only fills the dimension grouping; tag inventory, coverage, and the
                    untagged list still reflect the resource's own tags.
    shared          optional {"resource_ids": [...], "tag": {"key", "value"}, "method":
                    "proportional"|"even"|"fixed", "weights": {owner: weight}}. Matching resources are
                    removed from direct allocation and their cost is redistributed across the owner
                    groups (never to unallocated). With no recipient groups (or no matching fixed
                    weights) it stays `undistributed_usd`.

    Returns a dict:
      {
        "dimension", "total_usd", "allocated_usd", "unallocated_usd", "unallocated_pct",
        "groups": [{"owner", "monthly_usd", "pct", "resource_count", "inherited_usd",
                    "direct_usd", "shared_usd", "fully_loaded_usd"}...] sorted desc,
                    # monthly_usd == direct_usd (backward compatible); fully_loaded adds shared
        "unallocated": {"monthly_usd", "pct", "resource_count", "resources": [{resourceId, monthly_usd}...]},
        "untagged_resources": [{resourceId, monthly_usd}...],   # NO tags at all
        "untagged_usd",
        "tag_inventory": [{"key", "resource_count", "cost_usd", "pct"}...],   # every tag key present, ranked
        "recommended_coverage": [{"key", "present", "resource_count", "cost_usd", "pct"}...],  # in recommended order
        "missing_recommended": [key...],   # recommended keys with no usage at all
        "tag_hygiene": [{"canonical", "variants": {raw: cost}, "cost_affected"}...],
        "inherited_usd",
        "inheritance": {"enabled", "allocated_via_inheritance_usd", "resource_count"},
        "shared_costs": {"total_usd", "method", "resources": [{resourceId, monthly_usd}...],
                         "distribution": [{"owner", "shared_usd"}...], "undistributed_usd"},
        "undistributed_usd",
      }

    `allocated_usd` is the fully-loaded allocated amount, so
    allocated_usd + unallocated_usd + undistributed_usd == total_usd (to rounding).
    Untagged entries gain "inherited_owner"/"inherited_from" when inheritance filled the dimension.
    """
    costs = costs or {}
    tags = tags or {}
    dim = str(dimension).strip()
    rec_keys = tuple(recommended_keys) or RECOMMENDED_TAG_KEYS

    # index raw tag maps case-insensitively by resource id (raw keys/values preserved for display)
    tags_by_id = {_key(rid): (t or {}) for rid, t in tags.items()}
    inherited_by_scope = {
        _scope_key(scope): _tags_ci(t) for scope, t in (inherited_tags or {}).items()
    }

    shared_cfg = shared or {}
    shared_ids = {_key(r) for r in (shared_cfg.get("resource_ids") or [])}
    shared_tag = None
    if shared_cfg.get("tag"):
        tag_key = str(shared_cfg["tag"].get("key") or "").strip()
        if tag_key:
            tag_val = shared_cfg["tag"].get("value")
            shared_tag = (tag_key, _norm_val(tag_val) if tag_val is not None else None)
    shared_method = str(shared_cfg.get("method") or "proportional").strip().lower()
    if shared and shared_method not in SHARED_METHODS:
        raise ValueError(f"shared method must be one of {SHARED_METHODS}, got {shared_method!r}")
    shared_cost = 0.0
    shared_resources = []
    group_inherited = defaultdict(float)
    inherited_cost = 0.0
    inherited_count = 0

    group_cost = defaultdict(float)          # normalized owner value -> cost
    group_count = defaultdict(int)
    group_raw = defaultdict(lambda: defaultdict(float))  # norm -> {raw spelling: cost} (display + hygiene)
    key_cost = defaultdict(float)            # normalized tag key -> cost covered
    key_count = defaultdict(int)             # normalized tag key -> resource count
    key_raw = defaultdict(lambda: defaultdict(float))    # normalized tag key -> {raw key spelling: cost}
    unallocated_cost = 0.0
    unallocated = []                          # resources with no value for `dim`
    untagged = []                             # resources with NO tags at all
    total = 0.0

    for rid, monthly in costs.items():
        if not isinstance(monthly, (int, float)):
            continue
        total += monthly
        raw_tags = tags_by_id.get(_key(rid), {})
        ci = _tags_ci(raw_tags)

        # dimension grouping (shared resources are split later, not directly allocated)
        inherited_raw = inherited_from = None
        if shared and _is_shared(rid, ci, shared_ids, shared_tag):
            shared_cost += monthly
            shared_resources.append({"resourceId": rid, "monthly_usd": round(monthly, 2)})
        else:
            raw = _lookup_tag(ci, dim)
            if raw is None and inherited_by_scope:
                inherited_raw, inherited_from = _inherited_value(rid, inherited_by_scope, dim)
                raw = inherited_raw
            if raw is not None:
                norm = _norm_val(raw)
                group_cost[norm] += monthly
                group_count[norm] += 1
                group_raw[norm][str(raw).strip()] += monthly
                if inherited_raw is not None:
                    group_inherited[norm] += monthly
                    inherited_cost += monthly
                    inherited_count += 1
            else:
                unallocated_cost += monthly
                unallocated.append({"resourceId": rid, "monthly_usd": round(monthly, 2)})

        # tag inventory — count every tag key with a non-empty value on this resource
        present = False
        for raw_key, raw_val in raw_tags.items():
            if not _norm_val(raw_val):
                continue
            present = True
            kn = str(raw_key).strip().lower()
            key_cost[kn] += monthly
            key_count[kn] += 1
            key_raw[kn][str(raw_key).strip()] += monthly

        # untagged = no tags at all (dimension-independent governance list)
        if not present:
            entry = {"resourceId": rid, "monthly_usd": round(monthly, 2)}
            if inherited_raw is not None:
                entry["inherited_owner"] = str(inherited_raw).strip()
                entry["inherited_from"] = inherited_from
            untagged.append(entry)

    shared_split, undistributed = _split_shared(
        shared_cost, group_cost, shared_method, shared_cfg.get("weights")
    )
    allocated_cost = total - unallocated_cost - undistributed

    groups = []
    for norm, cost in group_cost.items():
        display = max(group_raw[norm].items(), key=lambda kv: kv[1])[0]  # most-costly raw spelling
        groups.append({
            "owner": display,
            "monthly_usd": round(cost, 2),
            "pct": _pct(cost, total),
            "resource_count": group_count[norm],
            "inherited_usd": round(group_inherited.get(norm, 0.0), 2),
            "direct_usd": round(cost, 2),
            "shared_usd": round(shared_split.get(norm, 0.0), 2),
            "fully_loaded_usd": round(cost + shared_split.get(norm, 0.0), 2),
        })
    groups.sort(key=lambda g: g["monthly_usd"], reverse=True)

    distribution = []
    for norm, amount in shared_split.items():
        display = max(group_raw[norm].items(), key=lambda kv: kv[1])[0]
        distribution.append({"owner": display, "shared_usd": round(amount, 2)})
    distribution.sort(key=lambda d: d["shared_usd"], reverse=True)
    shared_resources.sort(key=lambda r: r["monthly_usd"], reverse=True)

    unallocated.sort(key=lambda r: r["monthly_usd"], reverse=True)
    untagged.sort(key=lambda r: r["monthly_usd"], reverse=True)
    untagged_usd = sum(r["monthly_usd"] for r in untagged)

    # tag inventory — every key present, ranked by cost covered
    tag_inventory = []
    for kn, cost in key_cost.items():
        display = max(key_raw[kn].items(), key=lambda kv: kv[1])[0]  # most-costly raw key spelling
        tag_inventory.append({
            "key": display,
            "resource_count": key_count[kn],
            "cost_usd": round(cost, 2),
            "pct": _pct(cost, total),
        })
    tag_inventory.sort(key=lambda t: t["cost_usd"], reverse=True)

    # recommended coverage — for each recommended key, present? and how much cost it covers
    recommended_coverage = []
    missing_recommended = []
    for rk in rec_keys:
        kn = str(rk).strip().lower()
        present = kn in key_cost
        recommended_coverage.append({
            "key": rk,
            "present": present,
            "resource_count": key_count.get(kn, 0),
            "cost_usd": round(key_cost.get(kn, 0.0), 2),
            "pct": _pct(key_cost.get(kn, 0.0), total),
        })
        if not present:
            missing_recommended.append(rk)

    hygiene = []
    for norm, raws in group_raw.items():
        if len(raws) > 1:  # same owner spelled multiple ways -> splits their spend
            canonical = max(raws.items(), key=lambda kv: kv[1])[0]
            hygiene.append({
                "canonical": canonical,
                "variants": {k: round(v, 2) for k, v in sorted(raws.items(), key=lambda kv: kv[1], reverse=True)},
                "cost_affected": round(sum(raws.values()), 2),
            })
    hygiene.sort(key=lambda h: h["cost_affected"], reverse=True)

    return {
        "dimension": dim,
        "total_usd": round(total, 2),
        "allocated_usd": round(allocated_cost, 2),
        "unallocated_usd": round(unallocated_cost, 2),
        "unallocated_pct": _pct(unallocated_cost, total),
        "groups": groups,
        "unallocated": {
            "monthly_usd": round(unallocated_cost, 2),
            "pct": _pct(unallocated_cost, total),
            "resource_count": len(unallocated),
            "resources": unallocated[:top_n_resources],
        },
        "untagged_resources": untagged[:top_n_resources],
        "untagged_usd": round(untagged_usd, 2),
        "tag_inventory": tag_inventory,
        "recommended_coverage": recommended_coverage,
        "missing_recommended": missing_recommended,
        "tag_hygiene": hygiene,
        "inherited_usd": round(inherited_cost, 2),
        "inheritance": {
            "enabled": bool(inherited_by_scope),
            "allocated_via_inheritance_usd": round(inherited_cost, 2),
            "resource_count": inherited_count,
        },
        "shared_costs": {
            "total_usd": round(shared_cost, 2),
            "method": shared_method if shared else None,
            "resources": shared_resources[:top_n_resources],
            "distribution": distribution,
            "undistributed_usd": round(undistributed, 2),
        },
        "undistributed_usd": round(undistributed, 2),
    }


def choose_dimension(
    costs=None,
    tags=None,
    *,
    inherited_tags=None,
    candidates=OWNERSHIP_TAG_KEYS,
    default: str = DEFAULT_DIMENSION,
):
    """Pick the ownership tag key that allocates the most spend, so showback uses the tag the
    organization actually applies (e.g. `owner` or `costCenter`) instead of reporting 0% for a
    `team` tag nobody uses.

    Each candidate is scored with allocate_costs (tag inheritance included when supplied); ties
    keep the candidate order. When no candidate allocates anything, `default` is returned.

    Returns {"dimension", "allocated_pct", "reason", "candidates": [{"key", "allocated_usd",
    "allocated_pct"}...]} with candidates in the given order.
    """
    scored = []
    for key in candidates:
        result = allocate_costs(costs, tags, dimension=key, inherited_tags=inherited_tags)
        allocated = result["total_usd"] - result["unallocated_usd"]
        scored.append({
            "key": key,
            "allocated_usd": round(allocated, 2),
            "allocated_pct": round(100.0 - result["unallocated_pct"], 1) if result["total_usd"] else 0.0,
        })
    best = None
    for item in scored:
        if item["allocated_usd"] > 0 and (best is None or item["allocated_usd"] > best["allocated_usd"]):
            best = item
    if best is None:
        return {
            "dimension": default,
            "allocated_pct": 0.0,
            "reason": f"no ownership tag ({', '.join(candidates)}) allocates any spend; "
                      f"using '{default}'",
            "candidates": scored,
        }
    return {
        "dimension": best["key"],
        "allocated_pct": best["allocated_pct"],
        "reason": f"'{best['key']}' allocates the most spend ({best['allocated_pct']}%)",
        "candidates": scored,
    }


def _sum_by_key(costs):
    """{resourceId: usd} -> {normalized id: (display id, usd)}; non-numeric values are ignored."""
    out = {}
    for rid, usd in (costs or {}).items():
        if not isinstance(usd, (int, float)):
            continue
        k = _key(rid)
        display, prev = out.get(k, (rid, 0.0))
        out[k] = (display, prev + usd)
    return out


UNALLOCATED_OWNER = "(unallocated)"


def month_over_month(
    current_costs,
    previous_costs,
    *,
    dimension_tags=None,
    dimension: str = DEFAULT_DIMENSION,
    min_delta_usd: float = 10.0,
    top_n: int = 25,
    inherited_tags=None,
):
    """Month-over-month cost variance by owner and by resource (pure, offline).

    current_costs / previous_costs  {resourceId: usd} for the two months (case-insensitive ids)
    dimension_tags                  optional {resourceId: {tagKey: tagVal}} for owner lookup
    dimension                       the ownership tag key (default "team"); missing -> "(unallocated)"
    min_delta_usd                   resource movers with |delta| below this are not listed
    top_n                           cap per mover list
    inherited_tags                  optional {scopeId: {tagKey: tagVal}}, as in allocate_costs: a
                                    resource without the dimension tag takes its resource group's,
                                    then its subscription's, so owners match the allocation view

    Returns a dict:
      {
        "dimension", "current_usd", "previous_usd", "delta_usd", "delta_pct" (None if previous is 0),
        "by_owner": [{"owner", "current_usd", "previous_usd", "delta_usd", "delta_pct"}...],
        "movers": {"new", "removed", "increased", "decreased": [{"resourceId", "owner",
                   "previous_usd", "current_usd", "delta_usd", "delta_pct"}...]},
        "bridge": {"new_usd", "removed_usd", "increased_usd", "decreased_usd", "below_threshold_usd"},
      }
    Owner and mover lists are sorted by absolute delta (desc). The bridge buckets cover every
    resource, so they sum to delta_usd. Price-vs-usage decomposition is out of scope.
    """
    cur = _sum_by_key(current_costs)
    prev = _sum_by_key(previous_costs)
    tags_by_id = {_key(rid): _tags_ci(t) for rid, t in (dimension_tags or {}).items()}
    inherited_by_scope = {
        _scope_key(scope): _tags_ci(t) for scope, t in (inherited_tags or {}).items()
    }
    dim = str(dimension).strip()

    owner_cur = defaultdict(float)
    owner_prev = defaultdict(float)
    owner_raw = defaultdict(lambda: defaultdict(float))
    movers = {"new": [], "removed": [], "increased": [], "decreased": []}
    bridge = {"new_usd": 0.0, "removed_usd": 0.0, "increased_usd": 0.0,
              "decreased_usd": 0.0, "below_threshold_usd": 0.0}

    for k in sorted(set(cur) | set(prev)):
        display = (cur.get(k) or prev.get(k))[0]
        c = cur[k][1] if k in cur else 0.0
        p = prev[k][1] if k in prev else 0.0
        delta = c - p
        raw = _lookup_tag(tags_by_id.get(k, {}), dim)
        if raw is None and inherited_by_scope:
            raw, _ = _inherited_value(display, inherited_by_scope, dim)
        owner = str(raw).strip() if raw is not None else UNALLOCATED_OWNER
        norm = _norm_val(raw) if raw is not None else None  # None = unallocated
        owner_cur[norm] += c
        owner_prev[norm] += p
        owner_raw[norm][owner] += max(c, p)

        if k not in prev:
            bucket = "new"
        elif k not in cur:
            bucket = "removed"
        elif delta > 0:
            bucket = "increased"
        else:
            bucket = "decreased"
        if abs(delta) < min_delta_usd or (bucket in ("increased", "decreased") and delta == 0):
            bridge["below_threshold_usd"] += delta
            continue
        bridge[bucket + "_usd"] += delta
        movers[bucket].append({
            "resourceId": display,
            "owner": owner,
            "previous_usd": round(p, 2),
            "current_usd": round(c, 2),
            "delta_usd": round(delta, 2),
            "delta_pct": round(100.0 * delta / p, 1) if p else None,
        })

    for bucket in movers:
        movers[bucket].sort(key=lambda m: abs(m["delta_usd"]), reverse=True)
        movers[bucket] = movers[bucket][:top_n]

    by_owner = []
    for norm in set(owner_cur) | set(owner_prev):
        c, p = owner_cur[norm], owner_prev[norm]
        display = max(owner_raw[norm].items(), key=lambda kv: kv[1])[0]
        by_owner.append({
            "owner": display,
            "current_usd": round(c, 2),
            "previous_usd": round(p, 2),
            "delta_usd": round(c - p, 2),
            "delta_pct": round(100.0 * (c - p) / p, 1) if p else None,
        })
    by_owner.sort(key=lambda o: (-abs(o["delta_usd"]), o["owner"]))

    cur_total = sum(v for _, v in cur.values())
    prev_total = sum(v for _, v in prev.values())
    return {
        "dimension": dim,
        "current_usd": round(cur_total, 2),
        "previous_usd": round(prev_total, 2),
        "delta_usd": round(cur_total - prev_total, 2),
        "delta_pct": round(100.0 * (cur_total - prev_total) / prev_total, 1) if prev_total else None,
        "by_owner": by_owner,
        "movers": movers,
        "bridge": {k: round(v, 2) for k, v in bridge.items()},
    }


def _pct(part, whole) -> float:
    """part/whole as a rounded percentage; 0.0 when whole is 0."""
    if not whole:
        return 0.0
    return round(100.0 * part / whole, 1)


# ---------------------------------------------------------------------------------------------
# Cost-row helpers: UsageDetails (projected or raw), Cost Management exports, and FOCUS 1.0-1.3
# ---------------------------------------------------------------------------------------------

# Cost columns in preference order. USD columns first so mixed sources stay comparable;
# FOCUS EffectiveCost / BilledCost are in BillingCurrency and only used when no USD column exists.
# ("cost" is the skill's UsageDetails projection of properties.costInUSD.)
COST_FIELDS = (
    "costInUSD", "CostInUsd", "x_EffectiveCostInUsd", "cost",
    "EffectiveCost", "costInBillingCurrency", "CostInBillingCurrency", "BilledCost", "PreTaxCost",
)
# FOCUS 1.3 ServiceProviderName (the seller in marketplace scenarios) replaces the deprecated
# PublisherName (removed in FOCUS 1.4). ProviderName / InvoiceIssuerName are NOT the publisher:
# Microsoft exports set them to "Microsoft" for Marketplace rows too.
PUBLISHER_FIELDS = ("ServiceProviderName", "PublisherName")
PUBLISHER_CATEGORY_FIELDS = ("PublisherType", "x_PublisherCategory")
MARKETPLACE_CATEGORIES = ("marketplace", "vendor")
FIRST_PARTY_PUBLISHERS = ("microsoft", "microsoft corporation", "azure", "microsoft azure")
OFFER_FIELDS = ("ProductOrderName", "x_SkuOrderName", "Product", "ProductName", "ChargeDescription")
PLAN_FIELDS = ("PlanName", "x_SkuPlanName")
# FOCUS ChargeCategory values. Usage + Purchase are spend; the rest is reported, not allocated.
SPEND_CATEGORIES = ("Usage", "Purchase")
FOCUS_CHARGE_CATEGORIES = ("Usage", "Purchase", "Tax", "Credit", "Adjustment")
UNOWNED_OWNER = "(unallocated)"


def _row_ci(row):
    """Flatten a cost row to {lower-cased column: value}; merges a raw UsageDetails `properties`."""
    out = {}
    if not isinstance(row, dict):
        return out
    props = row.get("properties")
    if isinstance(props, dict):
        out.update({str(k).lower(): v for k, v in props.items()})
    out.update({str(k).lower(): v for k, v in row.items() if k != "properties"})
    return out


def _first(ci, names):
    """First non-empty value among `names` (case-insensitive); returns (value, column) or (None, None)."""
    for name in names:
        value = ci.get(name.lower())
        if value is not None and str(value).strip() != "":
            return value, name
    return None, None


def _row_cost(ci, cost_field=None):
    """Numeric cost of a row and the column it came from; (None, None) when absent / non-numeric."""
    names = (cost_field,) if cost_field else COST_FIELDS
    for name in names:
        value = ci.get(name.lower())
        if isinstance(value, bool) or value is None or str(value).strip() == "":
            continue
        try:
            return float(value), name
        except (TypeError, ValueError):
            continue
    return None, None


def _row_tags(ci):
    """Row tags as a dict: dict, FOCUS JSON object string, or export CSV `"k": "v"` without braces."""
    raw = ci.get("tags")
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    import json

    text = raw.strip()
    if not text.startswith("{"):
        text = "{" + text + "}"
    try:
        parsed = json.loads(text)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def charge_category(row):
    """FOCUS (ChargeCategory, is_correction) for a cost row.

    Uses FOCUS ChargeCategory / ChargeClass when present; otherwise maps the Cost Management
    ChargeType the way Microsoft's FOCUS conversion does (UnusedReservation / UnusedSavingsPlan ->
    Usage, Refund -> Purchase + correction, unknown -> Adjustment). Rows with neither are Usage.
    """
    ci = row if "__ci__" in row else _row_ci(row)
    cat = str(ci.get("chargecategory") or "").strip()
    if cat:
        match = next((c for c in FOCUS_CHARGE_CATEGORIES if c.lower() == cat.lower()), "Adjustment")
        return match, str(ci.get("chargeclass") or "").strip().lower() == "correction"
    ctype = str(ci.get("chargetype") or "").strip().lower()
    if ctype in ("", "usage", "unusedreservation", "unusedsavingsplan"):
        return "Usage", False
    if ctype == "refund":
        return "Purchase", True
    for c in ("Purchase", "Credit", "Tax"):
        if ctype == c.lower():
            return c, False
    return "Adjustment", False


def is_marketplace(row):
    """True for third-party (Marketplace / SaaS) charges.

    A PublisherType of "Marketplace" (Cost Management) or x_PublisherCategory of "Vendor"
    (Microsoft FOCUS export) is decisive. Otherwise a non-Microsoft ServiceProviderName (FOCUS 1.3+)
    or PublisherName counts, because Microsoft documents PublisherType as "Azure" for EA and
    pay-as-you-go rows even when the publisher is a third party.
    """
    ci = row if "__ci__" in row else _row_ci(row)
    category, _ = _first(ci, PUBLISHER_CATEGORY_FIELDS)
    if _norm_val(category) in MARKETPLACE_CATEGORIES:
        return True
    publisher, _ = _first(ci, PUBLISHER_FIELDS)
    return bool(_norm_val(publisher)) and _norm_val(publisher) not in FIRST_PARTY_PUBLISHERS


def costs_from_rows(rows, *, cost_field=None, include_categories=SPEND_CATEGORIES):
    """Aggregate cost rows (UsageDetails, Cost Management export, or FOCUS) to allocate_costs input.

    Returns {"costs": {resourceId: usd}, "excluded_usd": {ChargeCategory: usd},
    "corrections_usd", "unattributed_usd", "cost_fields": [columns used], "rows": n}.
    Credits, tax, and adjustments are kept out of `costs` and reported in `excluded_usd`; rows with
    no ResourceId are summed in `unattributed_usd`, never assigned.
    """
    costs = {}
    display = {}
    excluded = defaultdict(float)
    corrections = 0.0
    unattributed = 0.0
    used = []
    n = 0
    for row in rows or []:
        ci = _row_ci(row)
        usd, col = _row_cost(ci, cost_field)
        if usd is None:
            continue
        n += 1
        if col not in used:
            used.append(col)
        cat, is_corr = charge_category(dict(ci, __ci__=True))
        if cat not in include_categories:
            excluded[cat] += usd
            continue
        if is_corr:
            corrections += usd
        rid, _ = _first(ci, ("ResourceId", "InstanceId"))
        if rid is None:
            unattributed += usd
            continue
        k = _key(rid)
        display.setdefault(k, str(rid))
        costs[display[k]] = costs.get(display[k], 0.0) + usd
    return {
        "costs": {rid: round(v, 6) for rid, v in costs.items()},
        "excluded_usd": {k: round(v, 2) for k, v in sorted(excluded.items())},
        "corrections_usd": round(corrections, 2),
        "unattributed_usd": round(unattributed, 2),
        "cost_fields": used,
        "rows": n,
    }


def _marketplace_aggregate(rows, tags_by_id, inherited_by_scope, dim, cost_field):
    """Aggregate marketplace rows per (publisher, offer, plan) with owner attribution."""
    offers = {}
    totals = {"all_spend": 0.0, "excluded": defaultdict(float), "corrections": 0.0,
              "rows": 0, "marketplace_rows": 0, "cost_fields": []}
    for row in rows or []:
        ci = _row_ci(row)
        ci["__ci__"] = True
        usd, col = _row_cost(ci, cost_field)
        if usd is None:
            continue
        totals["rows"] += 1
        if col not in totals["cost_fields"]:
            totals["cost_fields"].append(col)
        cat, is_corr = charge_category(ci)
        market = is_marketplace(ci)
        if cat not in SPEND_CATEGORIES:
            if market:
                totals["excluded"][cat] += usd
            continue
        totals["all_spend"] += usd
        if not market:
            continue
        totals["marketplace_rows"] += 1
        if is_corr:
            totals["corrections"] += usd

        publisher = str(_first(ci, PUBLISHER_FIELDS)[0] or "(unknown publisher)").strip()
        offer = str(_first(ci, OFFER_FIELDS)[0] or "(unknown offer)").strip()
        plan = str(_first(ci, PLAN_FIELDS)[0] or "").strip()
        host = _first(ci, ("HostProviderName",))[0]
        key = (_norm_val(publisher), _norm_val(offer), _norm_val(plan))
        entry = offers.setdefault(key, {
            "publisher": publisher, "offer": offer, "plan": plan,
            "host_provider": str(host).strip() if host else None,
            "usd": 0.0, "categories": defaultdict(float), "owners": defaultdict(float),
            "owner_raw": defaultdict(lambda: defaultdict(float)), "unowned_usd": 0.0,
            "resources": defaultdict(float),
        })
        entry["usd"] += usd
        entry["categories"][cat] += usd

        rid = _first(ci, ("ResourceId", "InstanceId"))[0]
        rid = str(rid).strip() if rid else None
        if rid:
            entry["resources"][rid] += usd
        raw = None
        if rid and _key(rid) in tags_by_id:
            raw = _lookup_tag(tags_by_id[_key(rid)], dim)
        if raw is None:
            raw = _lookup_tag(_tags_ci(_row_tags(ci)), dim)
        if raw is None and rid and inherited_by_scope:
            raw, _ = _inherited_value(rid, inherited_by_scope, dim)
        if raw is None:
            entry["unowned_usd"] += usd
        else:
            norm = _norm_val(raw)
            entry["owners"][norm] += usd
            entry["owner_raw"][norm][str(raw).strip()] += abs(usd)
    return offers, totals


def _owner_display(entry, norm):
    return max(entry["owner_raw"][norm].items(), key=lambda kv: (kv[1], kv[0]))[0]


def _delta_pct(cur, prev):
    return round(100.0 * (cur - prev) / prev, 1) if prev else None


def marketplace_spend(
    rows,
    *,
    previous_rows=None,
    tags=None,
    dimension: str = DEFAULT_DIMENSION,
    inherited_tags=None,
    cost_field=None,
    min_delta_usd: float = 10.0,
    increase_pct: float = 25.0,
    top_n: int = 25,
):
    """Licensing & SaaS view: third-party Marketplace spend by publisher / offer / plan (pure, offline).

    rows / previous_rows  cost rows for the current and (optional) previous month: projected or raw
                          UsageDetails, Cost Management export rows, or FOCUS 1.0-1.3 rows
    tags                  optional {resourceId: {tagKey: tagVal}} (Resource Graph); falls back to the
                          row's own Tags, then `inherited_tags` (resource group, then subscription)
    dimension             ownership tag key (default "team"); no value -> "(unallocated)" (unowned)
    cost_field            force one cost column; default picks the first of COST_FIELDS per row

    Only Usage and Purchase charges (FOCUS ChargeCategory) count as spend; Credit / Tax / Adjustment
    on Marketplace rows are reported in `excluded_usd`. Refunds (ChargeClass Correction) stay in
    spend and are also summed in `corrections_usd`. Owner lookup mirrors allocate_costs.
    """
    tags_by_id = {_key(rid): _tags_ci(t) for rid, t in (tags or {}).items()}
    inherited_by_scope = {
        _scope_key(scope): _tags_ci(t) for scope, t in (inherited_tags or {}).items()
    }
    dim = str(dimension).strip()
    cur, totals = _marketplace_aggregate(rows, tags_by_id, inherited_by_scope, dim, cost_field)
    has_prev = previous_rows is not None
    prev, prev_totals = (
        _marketplace_aggregate(previous_rows, tags_by_id, inherited_by_scope, dim, cost_field)
        if has_prev else ({}, None)
    )

    offers_out = []
    by_publisher = {}
    by_owner = {}
    unowned = []
    flags = []
    for key in sorted(set(cur) | set(prev)):
        c_entry = cur.get(key)
        p_entry = prev.get(key)
        base = c_entry or p_entry
        c_usd = c_entry["usd"] if c_entry else 0.0
        p_usd = p_entry["usd"] if p_entry else 0.0
        delta = c_usd - p_usd
        if not has_prev:
            change = None
        elif p_entry is None:
            change = "new"
        elif c_entry is None:
            change = "removed"
        elif abs(delta) < min_delta_usd:
            change = "flat"
        else:
            change = "increased" if delta > 0 else "decreased"

        owners = []
        if c_entry:
            owners = [
                {"owner": _owner_display(c_entry, n), "usd": round(v, 2)}
                for n, v in c_entry["owners"].items()
            ]
            owners.sort(key=lambda o: (-o["usd"], o["owner"]))
        unowned_usd = c_entry["unowned_usd"] if c_entry else 0.0
        resources = sorted((c_entry or {}).get("resources", {}).items(), key=lambda kv: -kv[1])
        offer = {
            "publisher": base["publisher"],
            "offer": base["offer"],
            "plan": base["plan"],
            "host_provider": base["host_provider"],
            "current_usd": round(c_usd, 2),
            "previous_usd": round(p_usd, 2) if has_prev else None,
            "delta_usd": round(delta, 2) if has_prev else None,
            "delta_pct": _delta_pct(c_usd, p_usd) if has_prev else None,
            "change": change,
            "owner": owners[0]["owner"] if owners else UNOWNED_OWNER,
            "owners": owners,
            "unowned_usd": round(unowned_usd, 2),
            "resource_count": len(resources),
            "top_resources": [{"resourceId": r, "usd": round(v, 2)} for r, v in resources[:5]],
            "charge_categories": {
                k: round(v, 2) for k, v in sorted((c_entry or {}).get("categories", {}).items())
            },
        }
        offers_out.append(offer)

        pub = by_publisher.setdefault(_norm_val(base["publisher"]), {
            "publisher": base["publisher"], "current_usd": 0.0, "previous_usd": 0.0, "offer_count": 0,
        })
        pub["current_usd"] += c_usd
        pub["previous_usd"] += p_usd
        pub["offer_count"] += 1

        for entry, field in ((c_entry, "current_usd"), (p_entry, "previous_usd")):
            if not entry:
                continue
            for norm, v in entry["owners"].items():
                o = by_owner.setdefault(norm, {"owner": _owner_display(entry, norm),
                                               "current_usd": 0.0, "previous_usd": 0.0})
                o[field] += v
            if entry["unowned_usd"]:
                o = by_owner.setdefault(None, {"owner": UNOWNED_OWNER,
                                               "current_usd": 0.0, "previous_usd": 0.0})
                o[field] += entry["unowned_usd"]

        if unowned_usd > 0:
            unowned.append({
                "publisher": base["publisher"], "offer": base["offer"], "plan": base["plan"],
                "usd": round(unowned_usd, 2),
                "resourceIds": [r for r, _ in resources[:5]],
            })
            flags.append({"type": "unowned", "publisher": base["publisher"], "offer": base["offer"],
                          "plan": base["plan"], "usd": round(unowned_usd, 2),
                          "message": f"No '{dim}' owner for {base['publisher']} / {base['offer']} spend"})
        if change == "new" and c_usd >= min_delta_usd:
            flags.append({"type": "new_offer", "publisher": base["publisher"], "offer": base["offer"],
                          "plan": base["plan"], "usd": round(c_usd, 2),
                          "message": f"New Marketplace spend: {base['publisher']} / {base['offer']}"})
        elif change == "increased" and p_usd > 0 and 100.0 * delta / p_usd >= increase_pct:
            flags.append({"type": "increase", "publisher": base["publisher"], "offer": base["offer"],
                          "plan": base["plan"], "usd": round(delta, 2),
                          "message": f"{base['publisher']} / {base['offer']} up "
                                     f"{_delta_pct(c_usd, p_usd)}% month over month"})

    offers_out.sort(key=lambda o: (-o["current_usd"], o["publisher"], o["offer"], o["plan"]))
    publishers = sorted(
        ({
            "publisher": p["publisher"],
            "current_usd": round(p["current_usd"], 2),
            "previous_usd": round(p["previous_usd"], 2) if has_prev else None,
            "delta_usd": round(p["current_usd"] - p["previous_usd"], 2) if has_prev else None,
            "delta_pct": _delta_pct(p["current_usd"], p["previous_usd"]) if has_prev else None,
            "offer_count": p["offer_count"],
        } for p in by_publisher.values()),
        key=lambda p: (-p["current_usd"], p["publisher"]),
    )
    owners_out = sorted(
        ({
            "owner": o["owner"],
            "current_usd": round(o["current_usd"], 2),
            "previous_usd": round(o["previous_usd"], 2) if has_prev else None,
            "delta_usd": round(o["current_usd"] - o["previous_usd"], 2) if has_prev else None,
        } for o in by_owner.values()),
        key=lambda o: (-o["current_usd"], o["owner"]),
    )
    unowned.sort(key=lambda u: (-u["usd"], u["publisher"], u["offer"]))
    flag_rank = {"unowned": 0, "new_offer": 1, "increase": 2}
    flags.sort(key=lambda f: (flag_rank[f["type"]], -abs(f["usd"]), f["publisher"], f["offer"]))

    m_cur = sum(e["usd"] for e in cur.values())
    m_prev = sum(e["usd"] for e in prev.values())
    unowned_total = sum(e["unowned_usd"] for e in cur.values())
    warnings = []
    if len(totals["cost_fields"]) > 1:
        warnings.append("Rows mixed cost columns " + ", ".join(totals["cost_fields"])
                        + "; pass cost_field= to force one currency basis.")
    if totals["rows"] and not totals["marketplace_rows"]:
        warnings.append("No Marketplace rows found; check that the projection kept "
                        "publisherType / publisherName (or FOCUS ServiceProviderName).")
    return {
        "capability": "Licensing & SaaS",
        "dimension": dim,
        "total_usd": round(totals["all_spend"], 2),
        "marketplace_usd": round(m_cur, 2),
        "marketplace_pct": _pct(m_cur, totals["all_spend"]),
        "previous_marketplace_usd": round(m_prev, 2) if has_prev else None,
        "delta_usd": round(m_cur - m_prev, 2) if has_prev else None,
        "delta_pct": _delta_pct(m_cur, m_prev) if has_prev else None,
        "unowned_usd": round(unowned_total, 2),
        "unowned_pct": _pct(unowned_total, m_cur),
        "publishers": publishers[:top_n],
        "offers": offers_out[:top_n],
        "by_owner": owners_out,
        "unowned": unowned[:top_n],
        "flags": flags,
        "excluded_usd": {k: round(v, 2) for k, v in sorted(totals["excluded"].items())},
        "corrections_usd": round(totals["corrections"], 2),
        "rows": totals["rows"],
        "marketplace_rows": totals["marketplace_rows"],
        "cost_fields": totals["cost_fields"],
        "warnings": warnings,
    }
