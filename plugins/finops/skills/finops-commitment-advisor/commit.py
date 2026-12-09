"""FinOps commitment (rate optimization) advisor — pure, offline, deterministic.

Takes raw, read-only Azure API responses and returns one normalized rate-optimization view:

  * inventory      existing reservations (Microsoft.Capacity) and savings plans
                   (Microsoft.BillingBenefits) with 1/7/30-day utilization and expiry
  * underutilized  commitments whose utilization is below the threshold (wasted spend)
  * expiring       commitments expiring within the window with auto-renew off (coverage cliff)
  * purchases      reservation (Consumption reservationRecommendations) and savings plan
                   (Cost Management benefitRecommendations) purchase recommendations,
                   normalized to an estimated MONTHLY savings figure
  * coverage       commitment coverage from amortized UsageDetails (pricingModel) plus the
                   unused reservation / savings plan charges
  * hybrid_benefit Azure Hybrid Benefit candidates (Windows VMs / SQL VMs paying for licenses)

Savings normalization (both verified against the API reference samples):
  * reservationRecommendations.netSavings is projected over the full reservation TERM
    (P1Y and P3Y rows for identical usage differ by exactly the term ratio), so
    monthly = netSavings / term_months.
  * benefitRecommendations.recommendationDetails.savingsAmount covers the LOOK-BACK window
    (`totalHours`), so monthly = savingsAmount / totalHours * 730.

Reservation and savings plan recommendations cover the same eligible usage. They are
ALTERNATIVES, never additive: the headline uses the larger of the two families, and within
a family only the best term per SKU/scope is counted.

  * macc           Microsoft Azure Consumption Commitment burn-down (analyze_macc) from the
                   billing-account Consumption `lots` (source ConsumptionCommitment) and,
                   optionally, `events` responses: consumed-to-date, run-rate forecast to the
                   end date, projected shortfall/overage, required monthly burn and status.
                   When the caller cannot read the billing account it is reported as
                   "not_available", never as "no MACC".
"""

from datetime import date, datetime

HOURS_PER_MONTH = 730.0
_TERM_MONTHS = {"P1M": 1, "P1Y": 12, "P3Y": 36, "P5Y": 60}
_LOOKBACK_DAYS = {"last7days": 7, "last30days": 30, "last60days": 60}
_COMMITMENT_PRICING = {"reservation", "savingsplan"}
_UNUSED_CHARGE_TYPES = {"unusedreservation", "unusedsavingsplan"}
_WINDOWS_LICENSED = {"windows_server", "windows_client"}
_INVENTORY_ROLES = {
    "reservation": "Reservations Reader (/providers/Microsoft.Capacity)",
    "savings_plan": "Savings plan Reader (/providers/Microsoft.BillingBenefits)",
}


def _lower_keys(mapping):
    return {str(k).casefold(): v for k, v in (mapping or {}).items()}


def _num(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, dict):
        return _num(value.get("value"))
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if result != result or result in (float("inf"), float("-inf")):
        return None
    return result


def _currency(value, default=None):
    if isinstance(value, dict) and value.get("currency"):
        return str(value["currency"]).upper()
    return default


def _text(value):
    return str(value or "").strip()


def _props(item):
    props = item.get("properties") if isinstance(item, dict) else None
    return props if isinstance(props, dict) else {}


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


def _norm_id(value):
    return _text(value).rstrip("/").casefold()


def _in_boundary(scope_ids, managed_scopes):
    """True when every id is inside the managed boundary (or no boundary was supplied)."""
    if managed_scopes is None:
        return True
    managed = [_norm_id(s) for s in managed_scopes if _text(s)]
    for scope in scope_ids:
        norm = _norm_id(scope)
        if not any(norm == m or norm.startswith(m + "/") for m in managed):
            return False
    return True


def _recommendation_subscription(item, props):
    """Subscription a recommendation was computed for: properties.subscriptionId, else its id."""
    explicit = _text(props.get("subscriptionId"))
    if explicit:
        return explicit
    parts = _text(item.get("id")).strip("/").split("/")
    if len(parts) >= 2 and parts[0].casefold() == "subscriptions":
        return parts[1]
    return ""


def _subscription_in_boundary(subscription_id, managed_scopes):
    """False only when the subscription is known and no managed scope is it or lies inside it.

    A management-group scope cannot be resolved here, so it never excludes anything.
    """
    if managed_scopes is None or not _text(subscription_id):
        return True
    prefix = "/subscriptions/" + _text(subscription_id).strip("/").casefold()
    for scope in managed_scopes:
        norm = _norm_id(scope)
        if not norm:
            continue
        if norm == prefix or norm.startswith(prefix + "/") or not norm.startswith("/subscriptions/"):
            return True
    return False


def _utilization(props):
    aggregates = ((props.get("utilization") or {}).get("aggregates")) or []
    result = {}
    for agg in aggregates:
        grain = _num(agg.get("grain"))
        value = _num(agg.get("value"))
        if grain is not None and value is not None:
            result[int(grain)] = round(value, 2)
    return result


def _commitment(item, kind, as_of, managed_scopes):
    props = _props(item)
    applied_type = _text(props.get("userFriendlyAppliedScopeType") or props.get("appliedScopeType"))
    scope_props = props.get("appliedScopeProperties") or {}
    applied_ids = [s for s in (props.get("appliedScopes") or []) if _text(s)]
    for key in ("resourceGroupId", "subscriptionId", "managementGroupId"):
        if _text(scope_props.get(key)):
            applied_ids = [scope_props[key]]
            break
    shared = applied_type.casefold() in {"shared", "managementgroup"} or not applied_ids
    if not shared and not _in_boundary(applied_ids, managed_scopes):
        return None
    expiry = _parse_date(props.get("expiryDateTime") or props.get("expiryDate"))
    util = _utilization(props)
    commitment = props.get("commitment") or {}
    hourly = None
    if _text(commitment.get("grain")).casefold() == "hourly":
        hourly = _num(commitment.get("amount"))
    return {
        "id": _text(item.get("id")),
        "kind": kind,
        "name": _text(props.get("displayName") or item.get("name")),
        "sku": _text((item.get("sku") or {}).get("name")),
        "resource_type": _text(props.get("reservedResourceType"))
        or ("SavingsPlan" if kind == "savings_plan" else ""),
        "term": _text(props.get("term")),
        "quantity": _num(props.get("quantity")),
        "hourly_commitment": hourly,
        "commitment_currency": _text(commitment.get("currencyCode")).upper() or None,
        "applied_scope_type": applied_type or ("Shared" if shared else "Single"),
        "applied_scopes": applied_ids,
        "shared_scope": shared,
        "state": _text(props.get("displayProvisioningState") or props.get("provisioningState")),
        "renew": bool(props.get("renew")),
        "expiry_date": expiry.isoformat() if expiry else None,
        "days_to_expiry": (expiry - as_of).days if expiry else None,
        "utilization_1d": util.get(1),
        "utilization_7d": util.get(7),
        "utilization_30d": util.get(30),
    }


def _active(c):
    return c["state"].casefold() not in {"cancelled", "canceled", "expired", "failed"}


def _ri_recommendation(item, default_currency):
    props = _props(item)
    term = _text(props.get("term")).upper()
    months = _TERM_MONTHS.get(term)
    net = _num(props.get("netSavings"))
    if months is None or net is None:
        return None
    on_demand = _num(props.get("costWithNoReservedInstances"))
    with_ri = _num(props.get("totalCostWithReservedInstances"))
    return {
        "family": "reservation",
        "resource_type": _text(props.get("resourceType")),
        "sku": _text(props.get("skuName") or props.get("normalizedSize")),
        "location": _text(item.get("location") or props.get("location")),
        "scope": _text(props.get("scope")),
        "subscription_id": _recommendation_subscription(item, props),
        "term": term,
        "quantity": _num(props.get("recommendedQuantity")),
        "lookback": _text(props.get("lookBackPeriod")),
        "est_monthly_savings": round(net / months, 2),
        "savings_pct": round(100.0 * net / on_demand, 1) if on_demand else None,
        "est_monthly_cost_with_commitment": round(with_ri / months, 2) if with_ri else None,
        "hourly_commitment": None,
        "coverage_pct": None,
        "currency": _currency(props.get("netSavings"), default_currency),
    }


def _sp_recommendation(item, default_currency):
    props = _props(item)
    details = props.get("recommendationDetails") or {}
    savings = _num(details.get("savingsAmount"))
    hours = _num(props.get("totalHours"))
    if not hours:
        days = _LOOKBACK_DAYS.get(_text(props.get("lookBackPeriod")).casefold())
        hours = days * 24.0 if days else None
    if savings is None or not hours:
        return None
    total = _num(details.get("totalCost"))
    without = _num(props.get("costWithoutBenefit"))
    return {
        "family": "savings_plan",
        "resource_type": _text(props.get("armSkuName")) or "Compute_Savings_Plan",
        "sku": _text(props.get("armSkuName") or "Compute_Savings_Plan"),
        "location": "",
        "scope": _text(props.get("scope")),
        "subscription_id": _recommendation_subscription(item, props),
        "term": _text(props.get("term")).upper(),
        "quantity": None,
        "lookback": _text(props.get("lookBackPeriod")),
        "est_monthly_savings": round(savings / hours * HOURS_PER_MONTH, 2),
        "savings_pct": round(100.0 * savings / without, 1) if without else None,
        "est_monthly_cost_with_commitment": round(total / hours * HOURS_PER_MONTH, 2)
        if total else None,
        "hourly_commitment": _num(details.get("commitmentAmount")),
        "coverage_pct": _num(details.get("coveragePercentage")),
        "currency": _text(props.get("currencyCode")).upper() or default_currency,
    }


def _best_per_group(recs):
    """Keep the best term per SKU/scope; the other terms are alternatives, not extra savings.

    A Shared-scope recommendation is sized on usage that already includes every subscription,
    so a Single-scope recommendation for the same SKU is an alternative to it, never an
    addition.
    """
    def sku_key(rec):
        return (rec["family"], rec["resource_type"].casefold(), rec["sku"].casefold(),
                rec["location"].casefold(), rec["currency"])

    shared = {sku_key(rec) for rec in recs if rec["scope"].casefold() == "shared"}
    groups = {}
    for rec in recs:
        key = sku_key(rec)
        if key not in shared:
            key += (rec["scope"].casefold(), rec["subscription_id"].casefold())
        groups.setdefault(key, []).append(rec)
    result = []
    for members in groups.values():
        members.sort(key=lambda r: (-r["est_monthly_savings"], r["term"]))
        best = dict(members[0])
        best["alternatives"] = [
            {"term": r["term"], "est_monthly_savings": r["est_monthly_savings"]}
            for r in members[1:]
        ]
        result.append(best)
    return result


# Meter categories a reservation or savings plan can cover. Coverage is measured against these
# only: storage, networking, licences and other usage no commitment can cover would otherwise
# sit in the denominator and make fully covered compute look uncovered. A category that shows
# commitment-covered cost in the data is always treated as eligible too.
DEFAULT_ELIGIBLE_METER_CATEGORIES = (
    "Virtual Machines", "Azure App Service", "Container Instances", "Azure Container Apps",
    "Functions", "Azure Dedicated Host", "Azure Spring Apps", "Azure VMware Solution",
    "SQL Database", "SQL Managed Instance", "Azure Cosmos DB", "Azure Database for PostgreSQL",
    "Azure Database for MySQL", "Azure Database for MariaDB", "Azure Synapse Analytics",
    "Redis Cache", "Azure Databricks", "Azure Data Explorer",
)


def _coverage(rows, eligible_meter_categories=None):
    eligible = {_text(c).casefold() for c in (
        DEFAULT_ELIGIBLE_METER_CATEGORIES if eligible_meter_categories is None
        else eligible_meter_categories)}
    covered = unused = 0.0
    by_category = {}
    for row in rows:
        r = _lower_keys(row)
        cost = _num(r.get("cost") if r.get("cost") is not None else r.get("costinbillingcurrency"))
        if cost is None:
            continue
        charge = _text(r.get("chargetype")).casefold()
        if charge in _UNUSED_CHARGE_TYPES:
            unused += cost
            continue
        if charge and charge != "usage":
            continue
        pricing = _text(r.get("pricingmodel")).casefold().replace(" ", "")
        category = _text(r.get("metercategory")) or "(unknown)"
        bucket = by_category.setdefault(category, {"covered": 0.0, "on_demand": 0.0})
        if pricing in _COMMITMENT_PRICING:
            covered += cost
            bucket["covered"] += cost
        elif pricing in {"ondemand", ""}:
            bucket["on_demand"] += cost
    on_demand = other_on_demand = 0.0
    categories = []
    for name, b in by_category.items():
        if name.casefold() not in eligible and b["covered"] <= 0:
            other_on_demand += b["on_demand"]
            continue
        on_demand += b["on_demand"]
        subtotal = b["covered"] + b["on_demand"]
        if subtotal <= 0:
            continue
        categories.append({
            "meter_category": name,
            "covered_cost": round(b["covered"], 2),
            "on_demand_cost": round(b["on_demand"], 2),
            "coverage_pct": round(100.0 * b["covered"] / subtotal, 1),
        })
    total = covered + on_demand
    all_usage = total + other_on_demand
    categories.sort(key=lambda c: (-c["on_demand_cost"], c["meter_category"].casefold()))
    return {
        "covered_cost": round(covered, 2),
        # On-demand cost in commitment-eligible categories: the opportunity.
        "on_demand_cost": round(on_demand, 2),
        "coverage_pct": round(100.0 * covered / total, 1) if total > 0 else None,
        # Usage no commitment can cover; left out of coverage_pct.
        "other_on_demand_cost": round(other_on_demand, 2),
        "coverage_pct_all_usage": round(100.0 * covered / all_usage, 1) if all_usage > 0 else None,
        "unused_commitment_cost": round(unused, 2),
        "by_meter_category": categories[:10],
        "row_count": len(rows),
    }


def _hybrid_benefit(vms, sql_vms, costs, managed_scopes):
    costs = {_norm_id(k): v for k, v in (costs or {}).items()}
    candidates = []
    for vm in vms or []:
        rid = _text(vm.get("id") or vm.get("resourceId"))
        if not rid or not _in_boundary([rid], managed_scopes):
            continue
        props = _props(vm)
        os_disk = (props.get("storageProfile") or {}).get("osDisk") or {}
        os_type = _text(os_disk.get("osType") or vm.get("osType"))
        license_type = _text(props.get("licenseType") or vm.get("licenseType"))
        if os_type.casefold() == "windows" and license_type.casefold() not in _WINDOWS_LICENSED:
            candidates.append({
                "resourceId": rid,
                "license": "Windows Server",
                "current_license_type": license_type or "(none - pay-as-you-go Windows license)",
                "monthly_cost": _num(costs.get(_norm_id(rid))),
                "action": "Enable Azure Hybrid Benefit (licenseType=Windows_Server) if eligible "
                          "Windows Server licenses with Software Assurance are available",
            })
    for sql in sql_vms or []:
        rid = _text(sql.get("id") or sql.get("resourceId"))
        if not rid or not _in_boundary([rid], managed_scopes):
            continue
        props = _props(sql)
        license_type = _text(props.get("sqlServerLicenseType") or sql.get("sqlServerLicenseType"))
        edition = _text(props.get("sqlImageSku") or sql.get("sqlImageSku"))
        if license_type.casefold() == "payg" and edition.casefold() not in {"developer", "express"}:
            candidates.append({
                "resourceId": rid,
                "license": f"SQL Server {edition}".strip(),
                "current_license_type": license_type,
                "monthly_cost": _num(costs.get(_norm_id(rid))),
                "action": "Switch sqlServerLicenseType to AHUB if eligible SQL Server licenses "
                          "with Software Assurance are available",
            })
    candidates.sort(key=lambda c: (c["monthly_cost"] is None, -(c["monthly_cost"] or 0.0),
                                   c["resourceId"].casefold()))
    return candidates


DAYS_PER_MONTH = 365.25 / 12
_MACC_SOURCE = "consumptioncommitment"
_MACC_MIN_HISTORY_DAYS = 28
_MACC_SEVERITY = {"shortfall": 6, "at_risk": 5, "unknown": 4, "on_track": 3,
                  "not_started": 2, "met": 1, "canceled": 0}
_MACC_ACCESS = ("billing account Owner, Contributor or Reader (Microsoft Customer Agreement) or "
                "Enterprise Administrator (Enterprise Agreement); subscription RBAC does not grant "
                "billing-account read, and only direct MCA/EA accounts expose MACC")
_MACC_ELIGIBILITY_NOTE = (
    "Only MACC-eligible spend decrements the commitment: Azure services plus Azure Marketplace "
    "offers badged 'Azure benefit eligible' bought through the Azure portal on a subscription "
    "tied to the agreement (100% of the pretax amount). Usage covered by Azure credits or Azure "
    "prepayment does not decrement MACC (the prepayment purchase itself does), and charges "
    "covered by shortfall credits do not accrue. Balances update per invoice, not daily."
)
_MACC_ACTIONS = {
    "met": "Commitment met; no action required",
    "on_track": "On pace to meet the commitment by the end date; keep monitoring each invoice",
    "at_risk": "Burn is slightly below the required pace; review planned migrations and route "
               "eligible Azure Marketplace purchases through the Azure portal",
    "shortfall": "Projected to miss the commitment; Microsoft applies a shortfall charge for the "
                 "remaining balance at the end date - engage the Microsoft account team now",
    "not_started": "Commitment has not started yet",
    "canceled": "Commitment was canceled; new spend no longer decrements it",
    "unknown": "Not enough data to forecast; recheck after the next invoice",
}


def _event_lot_matches(event_props, lot_id, lot_name):
    ref = _norm_id(event_props.get("lotId"))
    if not ref:
        return False
    return ref == lot_id or (bool(lot_name) and ref.rsplit("/", 1)[-1] == lot_name)


def _month_index(day):
    return day.year * 12 + day.month - 1


def _iso(day):
    return day.isoformat() if day else None


def _macc_lot(item, events, as_of, at_risk_pct):
    props = _props(item)
    lot_id = _norm_id(item.get("id"))
    lot_name = _text(item.get("name")).casefold()
    original = props.get("originalAmount")
    closed = props.get("closedBalance")
    used = props.get("usedAmount")
    currency = (_currency(original) or _currency(closed) or _currency(used)
                or _text(props.get("billingCurrency") or props.get("creditCurrency")).upper()
                or None)
    commitment = _num(original)
    remaining = _num(closed)
    used_value = _num(used)
    if used_value is not None:
        consumed, consumed_source = used_value, "usedAmount"
    elif commitment is not None and remaining is not None:
        consumed, consumed_source = commitment - remaining, "originalAmount-closedBalance"
    else:
        consumed, consumed_source = None, None
    if remaining is None and commitment is not None and consumed is not None:
        remaining = commitment - consumed
    start = _parse_date(props.get("startDate"))
    end = _parse_date(props.get("expirationDate"))
    lot_status = _text(props.get("status")) or "None"

    lot_events = []
    for event in events or []:
        ev = _props(event)
        if not _event_lot_matches(ev, lot_id, lot_name):
            continue
        if _text(ev.get("eventType")) and _text(ev.get("eventType")).casefold() != "settledcharges":
            continue
        when = _parse_date(ev.get("transactionDate"))
        charge = _num(ev.get("charges"))
        if when is not None and charge is not None and when <= as_of:
            lot_events.append((when, abs(charge)))
    balance_as_of, balance_source = as_of, "as_of"
    trailing = None
    if lot_events:
        balance_as_of = max(d for d, _ in lot_events)
        balance_source = "latest_event"
        last_month = _month_index(balance_as_of)
        first_month = last_month - 2
        if start is not None and _month_index(start) <= first_month:
            total = sum(v for d, v in lot_events if first_month <= _month_index(d) <= last_month)
            trailing = round(total / 3.0, 2)

    term_days = (end - start).days if start and end else None
    elapsed_days = days_remaining = None
    lifetime = None
    if start and end:
        elapsed_days = max(0, min((balance_as_of - start).days, term_days))
        days_remaining = max(0, (end - balance_as_of).days)
        if consumed is not None and elapsed_days >= _MACC_MIN_HISTORY_DAYS:
            lifetime = round(consumed / (elapsed_days / DAYS_PER_MONTH), 2)
    if trailing is not None:
        run_rate, basis = trailing, "trailing_3_invoice_months"
    elif lifetime is not None:
        run_rate, basis = lifetime, "lifetime_average"
    else:
        run_rate, basis = None, None

    months_remaining = days_remaining / DAYS_PER_MONTH if days_remaining is not None else None
    projected = shortfall = overage = required = pace = None
    if remaining is not None and run_rate is not None and months_remaining is not None:
        future = run_rate * months_remaining
        gap = remaining - future
        shortfall = round(max(0.0, gap), 2)
        overage = round(max(0.0, -gap), 2)
        if consumed is not None:
            projected = round(consumed + future, 2)
    if remaining is not None and months_remaining:
        required = round(max(0.0, remaining) / months_remaining, 2)
        if run_rate is not None and required > 0:
            pace = round(100.0 * run_rate / required, 1)

    status_key = lot_status.casefold()
    if status_key == "complete" or (remaining is not None and remaining <= 0
                                     and status_key != "canceled"):
        status = "met"
    elif status_key == "canceled":
        status = "canceled"
    elif status_key == "expired":
        status = "shortfall" if remaining is not None and remaining > 0 else "unknown"
    elif status_key != "active":
        status = "unknown"
    elif start is not None and as_of < start:
        status = "not_started"
    elif remaining is None or end is None:
        status = "unknown"
    elif days_remaining == 0:
        status = "shortfall"
    elif pace is None:
        status = "unknown"
    elif pace >= 100.0:
        status = "on_track"
    elif pace >= at_risk_pct:
        status = "at_risk"
    else:
        status = "shortfall"

    def _r(value):
        return round(value, 2) if value is not None else None

    return {
        "id": _text(item.get("id")),
        "name": _text(item.get("name")),
        "lot_status": lot_status,
        "organization_type": _text(props.get("organizationType") or props.get("OrganizationType"))
        or None,
        "currency": currency,
        "commitment_amount": _r(commitment),
        "consumed_to_date": _r(consumed),
        "consumed_source": consumed_source,
        "remaining_balance": _r(remaining),
        "consumed_pct": round(100.0 * consumed / commitment, 1)
        if consumed is not None and commitment else None,
        "is_estimated_balance": bool(props.get("isEstimatedBalance")),
        "purchased_date": _iso(_parse_date(props.get("purchasedDate"))),
        "start_date": _iso(start),
        "end_date": _iso(end),
        "balance_as_of": balance_as_of.isoformat(),
        "balance_as_of_source": balance_source,
        "term_days": term_days,
        "elapsed_days": elapsed_days,
        "days_remaining": days_remaining,
        "time_elapsed_pct": round(100.0 * elapsed_days / term_days, 1)
        if term_days and elapsed_days is not None else None,
        "lifetime_monthly_burn": lifetime,
        "trailing_monthly_burn": trailing,
        "run_rate_monthly": run_rate,
        "forecast_basis": basis,
        "projected_consumption_at_end": projected,
        "projected_shortfall": shortfall,
        "projected_overage": overage,
        "required_monthly_burn": required,
        "pace_pct": pace,
        "status": status,
        "action": _MACC_ACTIONS[status],
    }


def analyze_macc(lots=None, events=None, *, as_of=None, unavailable=None, at_risk_pace_pct=90.0):
    """MACC burn-down from read-only Consumption API responses (no network).

    lots         `value` items from GET /providers/Microsoft.Billing/billingAccounts/{id}/
                 providers/Microsoft.Consumption/lots?$filter=source eq 'ConsumptionCommitment'.
                 Non-ConsumptionCommitment lots (credits) are ignored.
    events       optional `value` items from .../Microsoft.Consumption/events?$filter=lotsource eq
                 'ConsumptionCommitment' covering at least the last 4 months; enables the
                 trailing 3-invoice-month burn and dates the balance to the latest invoice.
    unavailable  reason string (or True) when the lots GET returned 403/failed or no billing
                 account is readable; returns status "not_available", never "none".
    at_risk_pace_pct  run rate at or above this % of the required monthly burn is "at_risk";
                 below it "shortfall"; at or above 100% "on_track".
    """

    today = as_of or date.today()
    base = {"evaluated": True, "eligibility_note": _MACC_ELIGIBILITY_NOTE}
    if unavailable or lots is None:
        reason = unavailable if isinstance(unavailable, str) and unavailable.strip() else (
            "billing account not readable" if unavailable else "lots not supplied")
        return dict(base, available=False, unavailable_reason=reason, status="not_available",
                    lots=[], ignored_lot_count=0, summary=None, warnings=[
                        f"MACC burn-down not available ({reason}) - requires {_MACC_ACCESS}. "
                        "The commitment was not evaluated; this is not the same as 'no MACC'."])

    warnings = []
    macc_lots = []
    ignored = 0
    for item in lots:
        props = _props(item)
        if _text(props.get("source")).casefold() != _MACC_SOURCE:
            ignored += 1
            continue
        macc_lots.append(_macc_lot(item, events, today, at_risk_pace_pct))
    macc_lots.sort(key=lambda r: (-_MACC_SEVERITY[r["status"]], r["end_date"] or "9999",
                                  r["name"].casefold()))
    if not macc_lots:
        return dict(base, available=True, unavailable_reason=None, status="none", lots=[],
                    ignored_lot_count=ignored, summary=None, warnings=[])

    if any(r["is_estimated_balance"] for r in macc_lots):
        warnings.append("Some MACC balances are estimates (isEstimatedBalance) and may change")
    if any(r["commitment_amount"] is None for r in macc_lots):
        warnings.append("Commitment amount missing for some MACC lots (e.g. a Contributor "
                        "organization in a multi-entity MACC); forecast uses the remaining balance")
    if any(r["balance_as_of_source"] == "as_of" and r["status"] not in {"met", "canceled"}
           for r in macc_lots):
        warnings.append("No MACC events supplied: the balance reflects the last invoice, so the "
                        "lifetime-average burn is conservative by up to one invoice cycle")
    if any(r["status"] in {"shortfall", "at_risk"} for r in macc_lots):
        warnings.append("MACC milestones (if any) are not exposed by the lots API; check the "
                        "Azure portal MACC blade for milestone due dates and amounts")

    active = [r for r in macc_lots if r["status"] not in {"met", "canceled"}
              and r["lot_status"].casefold() in {"active"}]
    focus = active or [max(macc_lots, key=lambda r: (r["end_date"] or "", r["name"]))]
    status = max((r["status"] for r in focus), key=lambda s: _MACC_SEVERITY[s])
    currencies = sorted({r["currency"] or "UNKNOWN" for r in focus})

    def _sum(field):
        values = [r[field] for r in focus]
        if len(currencies) != 1 or any(v is None for v in values):
            return None
        return round(sum(values), 2)

    if len(currencies) > 1:
        warnings.append("Active MACC lots span multiple currencies; summary amounts are omitted")
    ends = [r["end_date"] for r in focus if r["end_date"]]
    summary = {
        "status": status,
        "lot_count": len(macc_lots),
        "active_lot_count": len(active),
        "currency": currencies[0] if len(currencies) == 1 and currencies[0] != "UNKNOWN" else None,
        "commitment_amount": _sum("commitment_amount"),
        "consumed_to_date": _sum("consumed_to_date"),
        "remaining_balance": _sum("remaining_balance"),
        "run_rate_monthly": _sum("run_rate_monthly"),
        "required_monthly_burn": _sum("required_monthly_burn"),
        "projected_shortfall": _sum("projected_shortfall"),
        "projected_overage": _sum("projected_overage"),
        "nearest_end_date": min(ends) if ends else None,
    }
    return dict(base, available=True, unavailable_reason=None, status=status, lots=macc_lots,
                ignored_lot_count=ignored, summary=summary, warnings=warnings)


def analyze_commitments(*, reservations=None, savings_plans=None,
                        reservation_recommendations=None, benefit_recommendations=None,
                        usage_rows=None, vms=None, sql_vms=None, costs=None,
                        managed_scopes=None, currency=None, as_of=None,
                        low_utilization_pct=80.0, expiry_window_days=60,
                        min_monthly_savings=10.0, inventory_unavailable=None,
                        macc_lots=None, macc_events=None, macc_unavailable=None,
                        macc_at_risk_pace_pct=90.0, eligible_meter_categories=None):
    """Build the rate-optimization view from raw, read-only API responses.

    reservations                 `value` items from GET /providers/Microsoft.Capacity/reservations
    savings_plans                `value` items from GET /providers/Microsoft.BillingBenefits/savingsPlans
    reservation_recommendations  `value` items from GET .../Microsoft.Consumption/reservationRecommendations
    benefit_recommendations      `value` items from GET .../Microsoft.CostManagement/benefitRecommendations
    usage_rows                   prepare_usage_details(...)["included_rows"] from an AmortizedCost
                                 pull projected with pricingModel, meterCategory and chargeType
    vms / sql_vms                Resource Graph rows (id + properties) for Hybrid Benefit candidates
    costs                        {resourceId: monthly cost} to rank Hybrid Benefit candidates
    managed_scopes               effective ARM scopes; Single/RG-scoped commitments outside are
                                 dropped, and so are purchase recommendations computed for a
                                 subscription outside them
    eligible_meter_categories    meter categories a commitment can cover (coverage denominator);
                                 defaults to DEFAULT_ELIGIBLE_METER_CATEGORIES
    currency                     billing currency for amounts that do not carry one
    inventory_unavailable        kinds whose inventory GET failed (403/error), e.g.
                                 ["reservation", "savings_plan"]; reported as a coverage gap,
                                 never as "no commitments"
    macc_lots / macc_events      billing-account Consumption lots / events (see analyze_macc);
                                 omit both and macc_unavailable to skip MACC (result["macc"] None)
    macc_unavailable             reason (or True) when the billing-account lots GET was 403/failed
    """

    today = as_of or date.today()
    warnings = []
    unavailable = sorted({str(k) for k in (inventory_unavailable or [])
                          if str(k) in _INVENTORY_ROLES})
    if unavailable:
        roles = " / ".join(_INVENTORY_ROLES[k] for k in unavailable)
        warnings.append(
            f"Commitment inventory unavailable ({', '.join(k.replace('_', ' ') for k in unavailable)})"
            f" - grant {roles}; utilization and expiry were not evaluated for those commitments. "
            "Coverage and unused-commitment cost below come from amortized cost and remain valid."
        )

    inventory = []
    excluded = 0
    for kind, items in (("reservation", reservations), ("savings_plan", savings_plans)):
        for item in items or []:
            c = _commitment(item, kind, today, managed_scopes)
            if c is None:
                excluded += 1
            elif _active(c):
                inventory.append(c)
    if excluded:
        warnings.append(f"{excluded} single-scope commitment(s) outside the managed boundary "
                        "were excluded")
    if any(c["shared_scope"] for c in inventory):
        warnings.append("Shared/management-group commitments benefit usage beyond the managed "
                        "boundary; their utilization is reported for context, not attribution")
    inventory.sort(key=lambda c: (c["kind"], c["name"].casefold(), c["id"].casefold()))

    def _util(c):
        return c["utilization_30d"] if c["utilization_30d"] is not None else c["utilization_7d"]

    underutilized = []
    for c in inventory:
        util = _util(c)
        if util is None or util >= low_utilization_pct:
            continue
        action = ("Exchange, widen the applied scope (Shared/management group), or reduce "
                  "future purchases" if c["kind"] == "reservation" else
                  "Widen the applied scope or move eligible compute under the plan; do not "
                  "buy more until utilization recovers")
        underutilized.append(dict(c, utilization=util, action=action))
    underutilized.sort(key=lambda c: (c["utilization"], c["name"].casefold()))

    expiring = [
        dict(c, action="Decide renewal now: renew or replace to avoid falling back to "
                       "pay-as-you-go rates, or let it lapse deliberately")
        for c in inventory
        if c["days_to_expiry"] is not None and 0 <= c["days_to_expiry"] <= expiry_window_days
        and not c["renew"]
    ]
    expiring.sort(key=lambda c: (c["days_to_expiry"], c["name"].casefold()))

    raw_recs = []
    dropped = 0
    shared_recs = 0
    outside_recs = 0
    for parser, items in ((_ri_recommendation, reservation_recommendations),
                          (_sp_recommendation, benefit_recommendations)):
        for item in items or []:
            rec = parser(item, currency)
            if rec is None:
                dropped += 1
            elif managed_scopes is not None and rec["scope"].casefold() == "shared":
                shared_recs += 1
            elif not _subscription_in_boundary(rec["subscription_id"], managed_scopes):
                outside_recs += 1
            else:
                raw_recs.append(rec)
    if dropped:
        warnings.append(f"{dropped} recommendation(s) lacked term or savings data and were skipped")
    if shared_recs:
        warnings.append(f"{shared_recs} Shared-scope recommendation(s) are sized on billing-account "
                        "usage beyond the managed boundary and were excluded; request "
                        "properties/scope eq 'Single' for scoped savings")
    if outside_recs:
        warnings.append(f"{outside_recs} recommendation(s) for subscriptions outside the managed "
                        "boundary were excluded")
    purchases = [r for r in _best_per_group(raw_recs)
                 if r["est_monthly_savings"] >= min_monthly_savings]
    purchases.sort(key=lambda r: (-r["est_monthly_savings"], r["family"], r["sku"].casefold(),
                                  r["term"]))

    totals = {}
    for rec in purchases:
        fam = totals.setdefault(rec["currency"] or "UNKNOWN",
                                {"reservation": 0.0, "savings_plan": 0.0})
        fam[rec["family"]] += rec["est_monthly_savings"]
    currencies = sorted(totals)
    if len(currencies) > 1:
        warnings.append("Recommendations span multiple currencies; totals are per currency and "
                        "no single headline is computed")
    best_total = None
    best_family = None
    if len(currencies) == 1:
        fam = totals[currencies[0]]
        best_family = "reservation" if fam["reservation"] >= fam["savings_plan"] else "savings_plan"
        best_total = round(fam[best_family], 2)
    if {r["family"] for r in purchases} == {"reservation", "savings_plan"}:
        warnings.append("Reservation and savings plan recommendations cover the same usage; they "
                        "are alternatives, so the headline uses the larger family, not the sum")

    coverage = (_coverage(usage_rows, eligible_meter_categories)
                if usage_rows is not None else None)
    hub = _hybrid_benefit(vms, sql_vms, costs, managed_scopes)
    if hub:
        warnings.append("Azure Hybrid Benefit requires eligible licenses with Software Assurance "
                        "or qualifying subscriptions; verify entitlement before enabling")

    macc = None
    if macc_lots is not None or macc_unavailable:
        macc = analyze_macc(macc_lots, macc_events, as_of=today, unavailable=macc_unavailable,
                            at_risk_pace_pct=macc_at_risk_pace_pct)
        warnings.extend(macc["warnings"])

    if currencies and len(currencies) == 1:
        out_currency = currencies[0]
    else:
        out_currency = currency
    return {
        "as_of": today.isoformat(),
        "currency": out_currency,
        "headline": {
            "commitment_count": len(inventory),
            "inventory_unavailable": unavailable,
            "underutilized_count": len(underutilized),
            "expiring_count": len(expiring),
            "purchase_recommendation_count": len(purchases),
            "potential_monthly_savings": best_total,
            "best_family": best_family,
            "coverage_pct": coverage["coverage_pct"] if coverage else None,
            "unused_commitment_cost": coverage["unused_commitment_cost"] if coverage else None,
            "hybrid_benefit_candidates": len(hub),
            "macc_status": macc["status"] if macc else None,
        },
        "totals_by_currency": {k: {f: round(v, 2) for f, v in fam.items()}
                               for k, fam in sorted(totals.items())},
        "inventory": inventory,
        "underutilized": underutilized,
        "expiring": expiring,
        "purchases": purchases,
        "coverage": coverage,
        "hybrid_benefit": hub,
        "macc": macc,
        "warnings": warnings,
    }
