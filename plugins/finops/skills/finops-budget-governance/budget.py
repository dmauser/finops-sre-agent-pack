"""FinOps budget-governance — pure, offline, deterministic (no Azure calls).

Given the budgets returned by the read-only `GET Microsoft.Consumption/budgets` API,
evaluate each one against its amount: how much is spent month-to-date, where it is
forecast to land, which of the budget's own notification thresholds are breached, and
whether spend warrants a process gate (a human review before more is spent).

Design decisions (see SKILL.md):
  * Read-only. This never creates or edits a budget (that is the separate, planned
    `budget-editor` write skill). It only reads and reports.
  * Azure's own `forecastSpend` is used when present, but it is frequently absent on the
    GET response. When it is missing we compute a **linear run-rate** forecast in-sandbox
    (spend-so-far extrapolated across the current time-grain window) and label the source,
    so a budget is never left without a projection.
  * The budget's own `notifications` (each with a percent `threshold` and a `thresholdType`
    of Actual or Forecasted) are the customer's declared governance intent — we evaluate
    those directly rather than inventing thresholds, and fall back to sensible defaults only
    when a budget has none.
  * Empty input is a first-class result: "no budgets defined" is itself the finding (with a
    pointer to create one), not an error.

Input shape (the `value[]` array straight from the budgets GET; only these fields are read):

    [
      {
        "name": "monthly-sub",
        "id": ".../providers/Microsoft.Consumption/budgets/monthly-sub",
        "properties": {
          "amount": 1000.0,
          "category": "Cost",
          "timeGrain": "Monthly",
          "timePeriod": {"startDate": "2026-01-01T00:00:00Z", "endDate": "2027-01-01T00:00:00Z"},
          "currentSpend": {"amount": 640.0, "unit": "USD"},
          "forecastSpend": {"amount": 1120.0, "unit": "USD"},   # often absent
          "notifications": {
            "actual_80": {"enabled": true, "threshold": 80, "thresholdType": "Actual", "operator": "GreaterThan"},
            "fcst_100":  {"enabled": true, "threshold": 100, "thresholdType": "Forecasted", "operator": "GreaterThan"}
          }
        }
      }
    ]

Output: a single dict (see evaluate_budgets) — a per-budget evaluation, a portfolio summary,
and a `gates` list of the budgets that need a human decision. Feed it to a table / report.
"""

from collections import defaultdict
from datetime import date

# Fallback thresholds used ONLY when a budget declares no notifications of its own.
DEFAULT_ACTUAL_THRESHOLD = 100.0     # spent >= budget
DEFAULT_FORECAST_THRESHOLD = 100.0   # forecast to exceed budget
AT_RISK_PCT = 80.0                   # portfolio "at risk" band

# Calendar months per time-grain window. Windows are anchored at timePeriod.startDate (Azure
# requires budgets to start on the first of a month) and use real day counts.
_GRAIN_MONTHS = {
    "monthly": 1,
    "billingmonth": 1,
    "quarterly": 3,
    "billingquarter": 3,
    "annually": 12,
    "billingannual": 12,
}


def _num(value):
    """Return value as a finite float, or None. Numeric strings ("1500.0") are parsed."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if number == number and number not in (float("inf"), float("-inf")) else None


def _spend_amount(block):
    """Read a {'amount': .., 'unit': ..} spend block; return (amount|None, unit|None)."""
    if not isinstance(block, dict):
        return None, None
    return _num(block.get("amount")), block.get("unit")


def _pct(part, whole):
    """part/whole as a rounded percentage; None when whole is missing/zero."""
    if not whole:
        return None
    return round(100.0 * part / whole, 1)


def _parse_date(text):
    """Parse an ISO-ish date ('YYYY-MM-DD' or full timestamp) to date; None on failure."""
    if not text:
        return None
    try:
        return date.fromisoformat(str(text)[:10])
    except ValueError:
        return None


def _add_months(day, months):
    """Shift a first-of-month date by whole months."""
    total = day.year * 12 + (day.month - 1) + months
    return date(total // 12, total % 12 + 1, 1)


def _grain_window(time_grain, time_period, as_of):
    """Return the (start, end_exclusive) budget reset window that contains `as_of`.

    Recurring windows are anchored at timePeriod.startDate (first of a month) and step by
    the grain's calendar months, so July has 31 days, Q1 has 90/91, and a quarterly budget
    starting in February resets Feb/May/Aug/Nov. Without a startDate the window aligns to the
    calendar (month, quarter, or year). A window is clipped to timePeriod.endDate. Returns
    None for unknown grains or when `as_of` is outside the budget's active period.
    """
    grain = str(time_grain or "monthly").strip().lower()
    months = _GRAIN_MONTHS.get(grain)
    if months is None:
        return None
    start = _parse_date((time_period or {}).get("startDate"))
    end = _parse_date((time_period or {}).get("endDate"))
    if start is not None:
        anchor = date(start.year, start.month, 1)
        if as_of < start:
            return None
    else:
        anchor = date(as_of.year, ((as_of.month - 1) // months) * months + 1, 1)
    elapsed_months = (as_of.year - anchor.year) * 12 + (as_of.month - anchor.month)
    window_start = _add_months(anchor, (elapsed_months // months) * months)
    window_end = _add_months(window_start, months)
    if start is not None and start > window_start:
        window_start = start
    if end is not None:
        if end <= window_start:
            return None
        window_end = min(window_end, end)
    return window_start, window_end


def _grain_fraction_elapsed(time_grain, time_period, as_of):
    """Fraction (0, 1] of the current time-grain window with complete cost data at `as_of`.

    Cost data lags, so `as_of` itself is partial at best: only the days before it count as
    elapsed (never fewer than one). Counting `as_of` as a full day understates the run rate,
    by half on the second day of a window. Uses the real calendar length of the window.
    Returns None if the window can't be determined.
    """
    window = _grain_window(time_grain, time_period, as_of)
    if window is None:
        return None
    window_start, window_end = window
    days_in_window = (window_end - window_start).days
    if days_in_window <= 0:
        return None
    elapsed = (as_of - window_start).days
    elapsed = max(1, min(elapsed, days_in_window))
    return elapsed / days_in_window


def _notifications(props):
    """Yield (name, threshold_pct, thresholdType_lower, enabled) for each notification."""
    for name, n in (props.get("notifications") or {}).items():
        if not isinstance(n, dict):
            continue
        threshold = _num(n.get("threshold"))
        if threshold is None:
            continue
        ttype = str(n.get("thresholdType") or "Actual").strip().lower()
        enabled = n.get("enabled", True) is not False
        yield name, threshold, ttype, enabled


def evaluate_budgets(budgets=None, *, as_of=None, mtd_spend=None,
                     management_group_subscriptions=None):
    """Evaluate read-only Azure budgets against amount, forecast, and their own thresholds.

    budgets    the `value[]` list from GET Microsoft.Consumption/budgets (the full
               {"value": [...]} response or a single budget object is also accepted)
    as_of      date the evaluation is anchored to (defaults to today) — drives run-rate forecast
    mtd_spend  optional {budgetName: actual_month_to_date_usd} from an independent UsageDetails
               pull, used only to cross-check Azure's currentSpend and flag large discrepancies
    management_group_subscriptions
               optional {management group name or scope id: [subscription ids]} (all descendant
               subscriptions). With it, a subscription or resource-group budget under a
               management-group budget is treated as nested; without it the helper cannot tell
               and adds a warning when both kinds are present

    Returns a dict:
      {
        "as_of", "budget_count",
        "budgets": [ {name, scope, amount, currency, current_spend, pct_used,
                      forecast_spend, forecast_source, pct_forecast, status,
                      breached_notifications: [{name, threshold, type}],
                      mtd_crosscheck: {agent_mtd, azure_current, delta, delta_pct} | None } ... ],
        "summary": {currency, total_amount, total_current, total_forecast,
                    totals_by_currency, total_grain, other_grain_excluded, nested_excluded,
                    over_budget, forecast_over, at_risk, on_track, unknown, warnings},
                   # total_* are None when budgets span currencies (see totals_by_currency)
                   # total_* leave out budgets nested inside another budget (a narrower scope,
                   # a filtered or duplicate budget on the same scope); each carries
                   # nested_in=<parent name> (None otherwise)
                   # total_* cover one time grain (total_grain, monthly when any top-level
                   # budget is monthly): a monthly and an annual amount are never added.
                   # Every budget carries time_grain and in_totals.
                   # status "unknown": the budget has no readable amount, so it cannot be
                   # called on track
        "gates": [ {name, reason, status} ... ],   # budgets needing a human decision
        "no_budgets": bool,                          # True + guidance when nothing is defined
      }
    """
    if isinstance(budgets, dict):
        budgets = budgets.get("value") if "value" in budgets else [budgets]
    budgets = budgets or []
    mtd_spend = mtd_spend or {}
    today = as_of or date.today()
    # index the MTD cross-check case-insensitively by budget name
    mtd_by_name = {str(k).strip().lower(): _num(v) for k, v in mtd_spend.items()}

    if not budgets:
        return {
            "as_of": today.isoformat(),
            "budget_count": 0,
            "budgets": [],
            "summary": {
                "currency": None,
                "total_amount": 0.0, "total_current": 0.0, "total_forecast": 0.0,
                "totals_by_currency": {},
                "total_grain": None, "other_grain_excluded": 0, "nested_excluded": 0,
                "over_budget": 0, "forecast_over": 0, "at_risk": 0, "on_track": 0,
                "unknown": 0, "warnings": [],
            },
            "gates": [],
            "no_budgets": True,
        }

    evaluated = []
    unfiltered = []
    tally = defaultdict(int)
    totals_by_currency = {}

    for b in budgets:
        props = b.get("properties") or {}
        name = b.get("name") or props.get("name") or "(unnamed)"
        amount = _num(props.get("amount"))
        current, currency = _spend_amount(props.get("currentSpend"))
        current = current or 0.0
        currency = currency or "USD"

        # Forecast: prefer Azure's, else linear run-rate extrapolation of current spend.
        azure_forecast, _ = _spend_amount(props.get("forecastSpend"))
        if azure_forecast is not None:
            forecast, forecast_source = azure_forecast, "azure"
        else:
            frac = _grain_fraction_elapsed(props.get("timeGrain"), props.get("timePeriod"), today)
            if frac:
                forecast, forecast_source = round(current / frac, 2), "run-rate"
            else:
                forecast, forecast_source = None, "unavailable"

        pct_used = _pct(current, amount)
        pct_forecast = _pct(forecast, amount) if forecast is not None else None

        breached = _breached_notifications(props, pct_used, pct_forecast)
        status = _classify(amount, current, forecast, pct_used, breached)

        crosscheck = _mtd_crosscheck(mtd_by_name.get(str(name).strip().lower()), current)

        evaluated.append({
            "name": name,
            "scope": _scope_of(b, props),
            "time_grain": _grain_name(props.get("timeGrain")),
            "amount": round(amount, 2) if amount is not None else None,
            "currency": currency,
            "current_spend": round(current, 2),
            "pct_used": pct_used,
            "forecast_spend": forecast,
            "forecast_source": forecast_source,
            "pct_forecast": pct_forecast,
            "status": status,
            "breached_notifications": breached,
            "mtd_crosscheck": crosscheck,
        })

        tally[status] += 1
        unfiltered.append(not props.get("filter"))

    # The same money must enter the portfolio totals once. A budget is evaluated individually
    # but left out of the totals when an unfiltered budget already covers it: a narrower scope
    # (resource group in a subscription, subscription in a management group), a filtered budget
    # on the same scope, or a second unfiltered budget on the same scope and time grain. Only
    # an unfiltered parent is known to cover its children; a filtered parent may not.
    scopes = [str(e["scope"]).rstrip("/").casefold() for e in evaluated]
    members = _management_group_members(management_group_subscriptions)
    warnings = []

    def rank(k):
        amount = evaluated[k]["amount"]
        return (-(amount if amount is not None else -1.0), str(evaluated[k]["name"]).casefold(), k)

    def covers(j, i):
        parent, child = scopes[j], scopes[i]
        if j == i or not unfiltered[j] or not parent.startswith("/"):
            return False
        if child.startswith(parent + "/"):
            return True
        if child == parent:
            if not unfiltered[i]:
                return True
            # Two unfiltered budgets on one scope and grain watch the same spend: the larger
            # amount (then the name) stands for it, whatever order they were listed in.
            return evaluated[i]["time_grain"] == evaluated[j]["time_grain"] and rank(j) < rank(i)
        group = _management_group_of(parent)
        return bool(group) and _subscription_of(child) in members.get(group, ())

    for i, e in enumerate(evaluated):
        e["nested_in"] = next(
            (evaluated[j]["name"] for j in range(len(evaluated)) if covers(j, i)), None
        )
    unmapped = sorted({
        evaluated[j]["name"] for j, parent in enumerate(scopes)
        if unfiltered[j] and _management_group_of(parent)
        and _management_group_of(parent) not in members
        and any(_subscription_of(child) for child in scopes)
    })
    if unmapped:
        warnings.append(
            "Management-group budget(s) " + ", ".join(unmapped) + " and subscription or "
            "resource-group budgets are both in the portfolio totals; pass "
            "management_group_subscriptions so budgets inside those groups are not counted twice."
        )

    # A monthly and an annual amount are not the same kind of number, so the totals cover one
    # time grain: monthly when any top-level budget is monthly, else the most common grain.
    top_level = [e for e in evaluated if e["nested_in"] is None]
    grains = [e["time_grain"] for e in top_level]
    total_grain = None
    if grains:
        total_grain = "monthly" if "monthly" in grains else max(
            sorted(set(grains), key=str), key=grains.count
        )
    for e in evaluated:
        # A budget with no readable amount would add spend against a zero budget.
        e["in_totals"] = (e["nested_in"] is None and e["time_grain"] == total_grain
                          and e["amount"] is not None)
        if not e["in_totals"]:
            continue
        bucket = totals_by_currency.setdefault(
            e["currency"], {"total_amount": 0.0, "total_current": 0.0, "total_forecast": 0.0}
        )
        bucket["total_amount"] += e["amount"] or 0.0
        bucket["total_current"] += e["current_spend"]
        bucket["total_forecast"] += e["forecast_spend"] or 0.0
    nested = sum(1 for e in evaluated if e["nested_in"] is not None)
    other_grain = sum(1 for e in top_level if e["time_grain"] != total_grain)

    for bucket in totals_by_currency.values():
        for key in bucket:
            bucket[key] = round(bucket[key], 2)
    # Never add amounts in different currencies: portfolio totals are only reported when every
    # budget shares one currency; otherwise use totals_by_currency.
    single = next(iter(totals_by_currency.values())) if len(totals_by_currency) == 1 else None

    evaluated.sort(key=lambda e: _severity(e["status"]), reverse=True)
    gates = [
        {"name": e["name"], "reason": _gate_reason(e), "status": e["status"]}
        for e in evaluated if e["status"] in ("over_budget", "forecast_over")
    ]

    return {
        "as_of": today.isoformat(),
        "budget_count": len(evaluated),
        "budgets": evaluated,
        "summary": {
            "currency": next(iter(totals_by_currency)) if single else None,
            "total_amount": single["total_amount"] if single else None,
            "total_current": single["total_current"] if single else None,
            "total_forecast": single["total_forecast"] if single else None,
            "totals_by_currency": dict(sorted(totals_by_currency.items())),
            "total_grain": total_grain,
            "other_grain_excluded": other_grain,
            "nested_excluded": nested,
            "over_budget": tally["over_budget"],
            "forecast_over": tally["forecast_over"],
            "at_risk": tally["at_risk"],
            "on_track": tally["on_track"],
            "unknown": tally["unknown"],
            "warnings": warnings,
        },
        "gates": gates,
        "no_budgets": False,
    }


def _breached_notifications(props, pct_used, pct_forecast):
    """Which of the budget's own notification thresholds are currently breached.

    Falls back to default Actual/Forecast thresholds only when the budget declares none.
    A Forecasted-type threshold with no available forecast is skipped (cannot evaluate).
    """
    declared = list(_notifications(props))
    if not declared:
        declared = [
            ("default_actual", DEFAULT_ACTUAL_THRESHOLD, "actual", True),
            ("default_forecast", DEFAULT_FORECAST_THRESHOLD, "forecasted", True),
        ]

    breached = []
    for name, threshold, ttype, enabled in declared:
        if not enabled:
            continue
        measured = pct_forecast if ttype == "forecasted" else pct_used
        if measured is None:
            continue
        if measured >= threshold:
            breached.append({"name": name, "threshold": threshold, "type": ttype})
    breached.sort(key=lambda x: x["threshold"], reverse=True)
    return breached


def _classify(amount, current, forecast, pct_used, breached):
    """Bucket a budget: over_budget > forecast_over > at_risk > unknown > on_track.

    A budget with no readable amount is "unknown": nothing can be said about it, and calling
    it on track would hide an overrun.
    """
    if amount is None:
        return "unknown"
    if current >= amount:
        return "over_budget"
    if forecast is not None and forecast >= amount:
        return "forecast_over"
    if pct_used is not None and pct_used >= AT_RISK_PCT:
        return "at_risk"
    if any(b["type"] == "actual" for b in breached):
        return "at_risk"
    return "on_track"


def _mtd_crosscheck(agent_mtd, azure_current):
    """Compare an independent month-to-date sum to Azure's currentSpend; None if not provided."""
    if agent_mtd is None:
        return None
    delta = round(agent_mtd - azure_current, 2)
    return {
        "agent_mtd": round(agent_mtd, 2),
        "azure_current": round(azure_current, 2),
        "delta": delta,
        "delta_pct": _pct(abs(delta), azure_current),
    }


def _scope_of(budget, props):
    """Best-effort human scope: the budget's resource-group/subscription id path, else category."""
    bid = str(budget.get("id") or "")
    if "/providers/Microsoft.Consumption" in bid:
        return bid.split("/providers/Microsoft.Consumption")[0]
    return props.get("category") or "subscription"


def _gate_reason(e):
    """One-line reason a budget is gated."""
    if e["status"] == "over_budget":
        return f"{e['current_spend']} {e['currency']} spent vs {e['amount']} budget ({e['pct_used']}%)"
    return f"forecast {e['forecast_spend']} {e['currency']} vs {e['amount']} budget ({e['pct_forecast']}%, {e['forecast_source']})"


_SEVERITY = {"over_budget": 4, "forecast_over": 3, "at_risk": 2, "unknown": 1, "on_track": 0}

_GRAIN_NAMES = {
    "monthly": "monthly", "billingmonth": "monthly",
    "quarterly": "quarterly", "billingquarter": "quarterly",
    "annually": "annually", "billingannual": "annually",
}


def _grain_name(time_grain):
    """Normalized time grain: monthly, quarterly, annually, or None when not recognized."""
    return _GRAIN_NAMES.get(str(time_grain or "").strip().lower())


def _management_group_of(scope):
    """Management-group name (casefolded) of a management-group scope id, else ""."""
    marker = "/providers/microsoft.management/managementgroups/"
    scope = str(scope or "").rstrip("/").casefold()
    if not scope.startswith(marker):
        return ""
    return scope[len(marker):].split("/")[0]


def _subscription_of(scope):
    """Subscription id (casefolded) of a subscription or resource-group scope id, else ""."""
    parts = str(scope or "").strip("/").casefold().split("/")
    return parts[1] if len(parts) >= 2 and parts[0] == "subscriptions" else ""


def _management_group_members(mapping):
    """{management group name: {subscription id}} from names/scope ids, case-insensitively."""
    members = {}
    for group, subscriptions in (mapping or {}).items():
        name = _management_group_of(group) or str(group or "").strip().strip("/").casefold()
        if isinstance(subscriptions, str):
            subscriptions = [subscriptions]
        ids = members.setdefault(name, set())
        for subscription in subscriptions or ():
            text = str(subscription or "").strip()
            ids.add(_subscription_of(text) or text.strip("/").casefold())
    return members


def _severity(status):
    return _SEVERITY.get(status, 0)
