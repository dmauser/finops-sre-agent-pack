"""Effective Savings Rate and realized-savings ledger (skill: finops-kpi-scorecard).

Pure, dependency-free, deterministic logic (no Azure calls, no clock reads) for the FinOps
Framework "Rate optimization" and "KPIs & benchmarking" capabilities:

  * effective_savings_rate   ESR = (on-demand equivalent - actual amortized cost) / on-demand
                             equivalent, from AmortizedCost UsageDetails rows
  * monthly_resource_costs   resourceId -> 30-day-normalized cost, the "current cost" input of
                             the ledger
  * savings_ledger           recommendation lifecycle: identified -> actioned -> realized /
                             not_realized, comparing previously identified findings with the
                             current findings and current resource cost
  * ledger_records / parse_savings_ledger
                             compact text records so the ledger survives between scheduled runs
                             (agent memory or the prior report HTML), like forecast records

ESR follows the Microsoft FinOps toolkit savings conventions: total savings = ListCost -
EffectiveCost, and a row with no list (pay-as-you-go) price contributes zero savings rather than
inventing one. Unused reservation / savings plan rows have no on-demand equivalent, so they lower
ESR exactly like the waste they are.
"""

from __future__ import annotations

import html
import math
import re
from collections import defaultdict
from datetime import date
from urllib.parse import quote, unquote

SAVINGS_LEDGER_RECORD_PREFIX = "finops-savings-ledger:v1"
LEDGER_STATUSES = ("identified", "actioned", "realized", "not_realized")
_TERMINAL = {"realized", "not_realized"}
_EXCLUDED_CHARGE_TYPES = {"purchase", "refund", "tax", "roundingadjustment"}
_UNUSED_CHARGE_TYPES = {"unusedreservation", "unusedsavingsplan"}
_COMMITMENT_MODELS = {"reservation", "savingsplan", "savings plan"}

_ACTUAL_KEYS = ("effective_cost", "EffectiveCost", "effectiveCost", "cost", "costInUSD", "cost_usd",
                "costInBillingCurrency")
_LIST_KEYS = ("list_cost", "ListCost", "listCost", "paygCostInUSD", "paygCostInBillingCurrency",
              "payg_cost")
_PAYG_PRICE_KEYS = ("payGPrice", "PayGPrice", "paygPrice", "ListUnitPrice", "list_unit_price")
_SAVINGS_KEYS = ("estMonthlySavingsUsd", "estMonthlySavings", "monthly_savings_usd",
                 "est_monthly_savings", "savings_usd", "impact_usd", "estimated_monthly_savings")


def _num(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _first(row, keys):
    for key in keys:
        value = _num(row.get(key))
        if value is not None:
            return value
    return None


def _key_text(value):
    return str(value or "").strip().replace(" ", "").casefold()


def _date(value):
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _r(value):
    return round(value + 0.0, 2)


def _pct(part, whole):
    if not whole:
        return None
    return round(100.0 * part / whole, 1)


# --------------------------------------------------------------------------------------------
# Effective Savings Rate
# --------------------------------------------------------------------------------------------

def effective_savings_rate(rows, *, min_list_coverage_pct: float = 95.0):
    """Compute the Effective Savings Rate (ESR) from AmortizedCost UsageDetails rows.

    Query (read-only) Cost Management UsageDetails with `metric=AmortizedCost` and project at
    least `date, costInUSD (or effective cost), paygCostInUSD, payGPrice, quantity, pricingModel,
    chargeType, resourceId`. Per row:

      * actual        = effective_cost | EffectiveCost | cost | costInUSD (amortized)
      * on-demand eq. = list_cost | ListCost | paygCostInUSD, else payGPrice x quantity; when no
                        list price is available the row counts at its actual cost (savings 0,
                        the FinOps toolkit convention) and lowers `list_price_coverage_pct`
      * UnusedReservation / UnusedSavingsPlan rows have an on-demand equivalent of 0
      * Purchase, Refund, Tax and RoundingAdjustment rows are excluded (amortization already
        spreads commitment purchases over usage)

    ESR = (on-demand equivalent - actual) / on-demand equivalent. It may be negative when unused
    commitments cost more than the discounts deliver.
    """
    on_demand = actual = commitment_savings = other_savings = unused = 0.0
    covered_cost = 0.0
    used = 0
    excluded = defaultdict(int)
    months = defaultdict(lambda: [0.0, 0.0])
    for row in rows or ():
        if not isinstance(row, dict):
            excluded["invalid"] += 1
            continue
        charge = _key_text(row.get("chargeType") or row.get("ChargeCategory"))
        if charge in _EXCLUDED_CHARGE_TYPES:
            excluded[charge] += 1
            continue
        cost = _first(row, _ACTUAL_KEYS)
        if cost is None:
            excluded["no_cost"] += 1
            continue
        used += 1
        if charge in _UNUSED_CHARGE_TYPES:
            list_cost = 0.0
            unused += cost
            covered_cost += abs(cost)
        else:
            list_cost = _first(row, _LIST_KEYS)
            if list_cost is None:
                price = _first(row, _PAYG_PRICE_KEYS)
                qty = _num(row.get("quantity", row.get("Quantity")))
                if price is not None and qty is not None:
                    list_cost = price * qty
            if list_cost is None:
                list_cost = cost
            else:
                covered_cost += abs(cost)
                saved = list_cost - cost
                if _key_text(row.get("pricingModel") or row.get("PricingCategory")) in _COMMITMENT_MODELS \
                        or _key_text(row.get("PricingCategory")) == "committed":
                    commitment_savings += saved
                else:
                    other_savings += saved
        on_demand += list_cost
        actual += cost
        day = _date(row.get("date") or row.get("ChargePeriodStart") or row.get("usageDate"))
        if day is not None:
            bucket = months[day.strftime("%Y-%m")]
            bucket[0] += list_cost
            bucket[1] += cost

    total_abs = sum(abs(_first(r, _ACTUAL_KEYS) or 0.0) for r in rows or ()
                    if isinstance(r, dict) and _key_text(r.get("chargeType") or r.get("ChargeCategory"))
                    not in _EXCLUDED_CHARGE_TYPES)
    coverage = _pct(covered_cost, total_abs) if total_abs else None
    warnings = []
    if not used or on_demand <= 0:
        return {
            "available": False,
            "reason": "No usable amortized cost rows with an on-demand equivalent.",
            "on_demand_equivalent_usd": _r(on_demand), "actual_usd": _r(actual),
            "savings_usd": None, "esr_pct": None, "commitment_savings_usd": None,
            "other_discount_savings_usd": None, "unused_commitment_usd": _r(unused),
            "list_price_coverage_pct": coverage, "rows_used": used,
            "rows_excluded": dict(sorted(excluded.items())), "by_month": [],
            "warnings": ["Effective Savings Rate unavailable: no AmortizedCost rows with cost."]
            if not used else ["Effective Savings Rate unavailable: on-demand equivalent is zero."],
        }
    if coverage is not None and coverage < min_list_coverage_pct:
        warnings.append(
            f"Only {coverage}% of cost has a list (pay-as-you-go) price; rows without one count "
            "as zero savings, so ESR is understated. Project paygCostInUSD or payGPrice and quantity."
        )
    if unused > 0:
        warnings.append(f"Unused commitment of ${unused:,.2f} lowers ESR; review commitment utilization.")
    savings = on_demand - actual
    by_month = [
        {"month": m, "on_demand_equivalent_usd": _r(v[0]), "actual_usd": _r(v[1]),
         "esr_pct": _pct(v[0] - v[1], v[0]) if v[0] > 0 else None}
        for m, v in sorted(months.items())
    ]
    return {
        "available": True,
        "reason": None,
        "on_demand_equivalent_usd": _r(on_demand),
        "actual_usd": _r(actual),
        "savings_usd": _r(savings),
        "esr_pct": _pct(savings, on_demand),
        "commitment_savings_usd": _r(commitment_savings),
        "other_discount_savings_usd": _r(other_savings),
        "unused_commitment_usd": _r(unused),
        "list_price_coverage_pct": coverage,
        "rows_used": used,
        "rows_excluded": dict(sorted(excluded.items())),
        "by_month": by_month,
        "warnings": warnings,
    }


# --------------------------------------------------------------------------------------------
# Realized savings ledger
# --------------------------------------------------------------------------------------------

def monthly_resource_costs(rows, *, days=None):
    """Sum UsageDetails rows into {resourceId (casefolded): cost normalized to 30 days}.

    `days` is the length of the analyzed window; when omitted it is the number of distinct dates
    in the rows (at least 1). Rows without a resourceId or cost are skipped.
    """
    totals = defaultdict(float)
    dates = set()
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        rid = str(row.get("resourceId") or row.get("ResourceId") or "").strip().casefold()
        cost = _first(row, _ACTUAL_KEYS)
        if not rid or cost is None:
            continue
        totals[rid] += cost
        day = _date(row.get("date"))
        if day is not None:
            dates.add(day)
    window = days if days else max(1, len(dates))
    return {rid: _r(cost * 30.0 / window) for rid, cost in sorted(totals.items())}


def _finding_key(finding, default_source):
    rid = str(finding.get("resourceId") or finding.get("resource_id") or "").strip()
    if not rid:
        return None, None
    source = str(finding.get("source") or default_source or "finding").strip().casefold()
    return f"{rid.casefold()}|{source}", source


def savings_ledger(previous_entries, current_findings, *, as_of, resource_costs=None,
                   source="finding", grace_days: int = 30, realized_fraction: float = 0.5,
                   cap_at_estimate: bool = True, retain_days: int = 365, max_entries: int = 500):
    """Advance the recommendation lifecycle and report realized monthly savings.

    previous_entries: the prior ledger (`savings_ledger(...)["entries"]` or
        `parse_savings_ledger(text)`); empty on the first run.
    current_findings: this run's open recommendations (waste, rightsizing, commitments...), each
        with a `resourceId`, an estimated monthly saving and optional `source`. Findings without a
        resourceId cannot be tracked and are counted in `untracked_findings`.
    resource_costs: `monthly_resource_costs(...)` for the current period, or None when cost data
        was not pulled (closed findings then stay "actioned").

    Entries are kept per (resourceId, source), but every summary total counts one figure per
    resource (the largest), so a resource flagged by two skills is not counted or realized twice.

    Lifecycle per (resourceId, source):
      * still recommended                     -> identified (baseline and first date kept)
      * no longer recommended, no cost data   -> actioned
      * cost dropped >= realized_fraction x estimate -> realized (savings capped at the estimate
        so unrelated cuts are not claimed); a resource absent from cost data counts as deleted
      * otherwise actioned while within grace_days of closure, then not_realized
    realized / not_realized are terminal until they age out after retain_days; a terminal entry
    whose finding reappears is reopened as identified.
    """
    as_of = _date(as_of)
    if as_of is None:
        raise ValueError("as_of must be a date or ISO date string")
    costs = None
    if resource_costs is not None:
        costs = {str(k).strip().casefold(): _num(v) or 0.0 for k, v in resource_costs.items()}
    prior = {}
    for entry in previous_entries or ():
        if isinstance(entry, dict) and entry.get("key"):
            prior[str(entry["key"])] = dict(entry)

    current = {}
    untracked = 0
    for finding in current_findings or ():
        if not isinstance(finding, dict):
            continue
        key, src = _finding_key(finding, source)
        if key is None:
            untracked += 1
            continue
        est = _first(finding, _SAVINGS_KEYS) or 0.0
        rid = str(finding.get("resourceId") or finding.get("resource_id")).strip()
        if key in current:
            # Two findings for one resource describe the same money: keep the larger estimate.
            current[key]["est"] = max(current[key]["est"], est)
        else:
            current[key] = {"resourceId": rid, "source": src, "est": est}

    entries = []
    newly_realized = {}
    for key in sorted(set(prior) | set(current)):
        old = prior.get(key)
        new = current.get(key)
        rid_cf = key.rsplit("|", 1)[0]
        if new is not None:
            reopen = old is not None and old.get("status") in _TERMINAL
            keep = old is not None and not reopen
            baseline = old.get("baseline_usd") if keep else None
            if baseline is None and costs is not None:
                baseline = costs.get(rid_cf)
            entries.append({
                "key": key, "resourceId": new["resourceId"], "source": new["source"],
                "status": "identified", "est_monthly_usd": _r(new["est"]),
                "baseline_usd": None if baseline is None else _r(baseline),
                "first_identified": (old.get("first_identified") if keep else None) or as_of.isoformat(),
                "closed": None, "realized_monthly_usd": None,
            })
            continue
        entry = dict(old)
        status = entry.get("status")
        if status in _TERMINAL:
            closed = _date(entry.get("closed")) or as_of
            if (as_of - closed).days <= retain_days:
                entries.append(entry)
            continue
        closed = _date(entry.get("closed")) or as_of
        entry["closed"] = closed.isoformat()
        est = _num(entry.get("est_monthly_usd")) or 0.0
        baseline = _num(entry.get("baseline_usd"))
        if costs is None or baseline is None:
            entry["status"] = "actioned"
            entry["realized_monthly_usd"] = None
        else:
            drop = max(0.0, baseline - costs.get(rid_cf, 0.0))
            if cap_at_estimate and est > 0:
                drop = min(drop, est)
            entry["realized_monthly_usd"] = _r(drop)
            if est > 0 and drop >= realized_fraction * est:
                entry["status"] = "realized"
                newly_realized[rid_cf] = max(newly_realized.get(rid_cf, 0.0), drop)
            elif (as_of - closed).days > grace_days:
                entry["status"] = "not_realized"
            else:
                entry["status"] = "actioned"
        entries.append(entry)

    if len(entries) > max_entries:
        rank = {"identified": 0, "actioned": 1, "realized": 2, "not_realized": 3}
        entries.sort(key=lambda e: (rank.get(e.get("status"), 4), -(_num(e.get("est_monthly_usd")) or 0.0),
                                    e["key"]))
        entries = sorted(entries[:max_entries], key=lambda e: e["key"])

    def per_resource(statuses, field):
        # A resource flagged by two sources (waste and rightsizing) is one saving: each total
        # counts the largest figure per resource, so the same cost drop is never claimed twice.
        best = {}
        for e in entries:
            if e.get("status") in statuses:
                rid = str(e["key"]).rsplit("|", 1)[0]
                best[rid] = max(best.get(rid, 0.0), _num(e.get(field)) or 0.0)
        return sum(best.values())

    def total(status, field="est_monthly_usd"):
        return _r(per_resource((status,), field))

    counts = {s: sum(1 for e in entries if e.get("status") == s) for s in LEDGER_STATUSES}
    realized = total("realized", "realized_monthly_usd")
    terminal_est = per_resource(_TERMINAL, "est_monthly_usd")
    action_days = [
        (_date(e["closed"]) - _date(e["first_identified"])).days
        for e in entries
        if e.get("status") != "identified" and _date(e.get("closed")) and _date(e.get("first_identified"))
    ]
    warnings = []
    if untracked:
        warnings.append(f"{untracked} finding(s) without a resourceId cannot be tracked to realization.")
    if costs is None and counts["actioned"]:
        warnings.append("No current resource costs supplied; closed findings stay 'actioned' until cost is checked.")
    return {
        "as_of": as_of.isoformat(),
        "entries": entries,
        "counts": counts,
        "summary": {
            "identified_usd": total("identified"),
            "actioned_usd": total("actioned"),
            "realized_monthly_usd": realized,
            "realized_annualized_usd": _r(realized * 12),
            "newly_realized_usd": _r(sum(newly_realized.values())),
            "not_realized_usd": total("not_realized"),
            "realization_rate_pct": _pct(realized, terminal_est) if terminal_est > 0 else None,
            "avg_days_to_action": round(sum(action_days) / len(action_days), 1) if action_days else None,
        },
        "untracked_findings": untracked,
        "warnings": warnings,
    }


# --------------------------------------------------------------------------------------------
# Persistence between runs
# --------------------------------------------------------------------------------------------

def _fmt(value):
    return "-" if value is None else (f"{value:.2f}" if isinstance(value, float) else str(value))


def ledger_records(ledger):
    """Return one `finops-savings-ledger:v1 ...` line per entry, sorted by key."""
    entries = ledger.get("entries", ledger) if isinstance(ledger, dict) else ledger
    lines = []
    for e in sorted(entries or (), key=lambda x: x["key"]):
        rid = str(e.get("resourceId") or e["key"].rsplit("|", 1)[0])
        tokens = [
            f"key={quote(rid, safe='')}",
            f"source={quote(str(e.get('source') or 'finding'), safe='')}",
            f"status={e.get('status')}",
            f"est={_fmt(_num(e.get('est_monthly_usd')))}",
            f"baseline={_fmt(_num(e.get('baseline_usd')))}",
            f"identified={e.get('first_identified') or '-'}",
            f"closed={e.get('closed') or '-'}",
            f"realized={_fmt(_num(e.get('realized_monthly_usd')))}",
        ]
        lines.append(f"{SAVINGS_LEDGER_RECORD_PREFIX} " + " ".join(tokens))
    return lines


_RECORD = re.compile(re.escape(SAVINGS_LEDGER_RECORD_PREFIX) + r"((?:\s+[a-z]+=[^\s<\"']+)+)")


def parse_savings_ledger(text):
    """Parse ledger records from memory text or a prior report's HTML; the last record per key wins."""
    found = {}
    for match in _RECORD.finditer(html.unescape(str(text or ""))):
        fields = dict(tok.split("=", 1) for tok in match.group(1).split())
        status = fields.get("status")
        if status not in LEDGER_STATUSES or "key" not in fields:
            continue

        def val(name):
            raw = fields.get(name, "-")
            return None if raw in ("-", "") else raw

        rid = unquote(fields["key"])
        source = unquote(fields.get("source") or "finding").casefold()
        key = f"{rid.casefold()}|{source}"
        found[key] = {
            "key": key, "resourceId": rid, "source": source, "status": status,
            "est_monthly_usd": _num(val("est")) or 0.0,
            "baseline_usd": _num(val("baseline")),
            "first_identified": val("identified"),
            "closed": val("closed"),
            "realized_monthly_usd": _num(val("realized")),
        }
    return [found[k] for k in sorted(found)]


__all__ = [
    "SAVINGS_LEDGER_RECORD_PREFIX",
    "LEDGER_STATUSES",
    "effective_savings_rate",
    "monthly_resource_costs",
    "savings_ledger",
    "ledger_records",
    "parse_savings_ledger",
]
