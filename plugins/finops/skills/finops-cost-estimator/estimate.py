"""Shift-left pre-deployment cost estimator for Azure (deterministic, offline, read-only).

Prices a planned change set — a Terraform plan (`terraform show -json`), a Bicep/ARM what-if
(`az deployment ... what-if --no-pretty-print -o json`), or a simple resource list — against rows
already fetched from the unauthenticated Azure Retail Prices API
(https://prices.azure.com/api/retail/prices). This module never calls the network: the agent
fetches price pages, and this module only matches and computes, so results are reproducible.

Rules:
  * A line is priced only when exactly one retail price matches it. No match, several distinct
    matching prices, or a usage-based meter without `monthly_usage` makes the line `unknown`;
    a resource type with no pricing map is `unmapped`. The estimator never guesses a price.
  * Monthly cost uses 730 hours unless a line sets `hours` (0-744).
  * For modified/deleted resources the delta is measured against the actual run-rate from
    UsageDetails (`current_costs`) when provided, otherwise against the list price of the
    before-state.
  * Reservation and savings-plan prices are shown for awareness only and are never subtracted
    from the estimate.
  * Cheaper regions/SKUs are suggested only when supplied price rows support the saving.

Public helpers:
  build_price_filter(...), price_queries(changes, ...), collect_price_pages(*chains),
  parse_terraform_plan(plan), parse_what_if(what_if), normalize_resource_list(items),
  parse_unit(unit_of_measure), estimate(changes, price_rows, ...).
"""

from __future__ import annotations

import json
import re
from urllib.parse import quote

HOURS_PER_MONTH = 730
MAX_HOURS_PER_MONTH = 744
RETAIL_PRICES_URL = "https://prices.azure.com/api/retail/prices"
RETAIL_PRICES_API_VERSION = "2023-01-01-preview"
VM_SERVICE = "Virtual Machines"

_EXCLUDED_METER_MARKERS = ("spot", "low priority")
_HOUR_UNITS = {"hour", "hours", "hrs", "hr"}
_DAY_UNITS = {"day", "days"}
_MONTH_UNITS = {"month", "months"}
_SPEC_FIELDS = ("service_name", "sku", "region", "quantity", "hours", "os", "meter_name",
                "product_name", "monthly_usage")


# --------------------------------------------------------------------------- small utilities

def _text(value):
    if value is None:
        return ""
    return str(value).strip()


def _fold(value):
    return _text(value).casefold()


def _region(value):
    """Normalize 'West Europe' / 'westeurope' to the ARM region name 'westeurope'."""
    return re.sub(r"[\s_-]+", "", _fold(value))


def _number(value, default=None):
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _round(value):
    return None if value is None else round(float(value), 2)


def _get(mapping, *path, default=None):
    """Case-insensitive nested lookup (Retail Prices pages use `Items`/`NextPageLink`)."""

    current = mapping
    for key in path:
        if not isinstance(current, dict):
            return default
        if key in current:
            current = current[key]
            continue
        lowered = {str(k).casefold(): v for k, v in current.items()}
        if str(key).casefold() not in lowered:
            return default
        current = lowered[str(key).casefold()]
    return current if current is not None else default


def _price(row):
    return _number(_get(row, "retailPrice", default=_get(row, "unitPrice")))


def _odata_literal(value):
    return "'" + _text(value).replace("'", "''") + "'"


# --------------------------------------------------------------------------- price queries

def build_price_filter(service_name, arm_sku_name=None, arm_region_name=None,
                       price_type="Consumption"):
    """Build an OData $filter for the Retail Prices API (values are case-sensitive)."""

    if not _text(service_name):
        raise ValueError("service_name is required to build a price filter")
    clauses = [f"serviceName eq {_odata_literal(service_name)}"]
    if _text(arm_sku_name):
        clauses.append(f"armSkuName eq {_odata_literal(arm_sku_name)}")
    if _text(arm_region_name):
        clauses.append(f"armRegionName eq {_odata_literal(_region(arm_region_name))}")
    if _text(price_type):
        clauses.append(f"priceType eq {_odata_literal(price_type)}")
    return " and ".join(clauses)


def _price_url(filter_text, currency):
    query = f"api-version={RETAIL_PRICES_API_VERSION}"
    if currency:
        query += f"&currencyCode={quote(_odata_literal(currency.upper()))}"
    return f"{RETAIL_PRICES_URL}?{query}&$filter={quote(filter_text)}"


def price_queries(changes, *, currency="USD", include_reservations=True,
                  include_other_regions=False, alternative_skus=None):
    """Return the distinct Retail Prices API requests needed to price `changes`.

    Each item is {"filter": <OData $filter>, "url": <GET url>}. Follow `NextPageLink` on every
    response until it is null. `include_other_regions` drops the region clause from the
    consumption query so the same SKU can be compared across regions; `alternative_skus`
    ({sku: [candidate skus]}) adds same-region queries for caller-chosen SKU alternatives.
    """

    alternative_skus = {_fold(k): v for k, v in (alternative_skus or {}).items()}
    keys = []
    for change in changes or ():
        for spec in (change.get("before"), change.get("after")):
            if not spec or not spec.get("service_name") or not spec.get("sku"):
                continue
            region = None if include_other_regions else spec.get("region")
            keys.append((spec["service_name"], spec["sku"], region, "Consumption"))
            if include_reservations:
                keys.append((spec["service_name"], spec["sku"], spec.get("region"), "Reservation"))
            for candidate in alternative_skus.get(_fold(spec["sku"]), ()):
                keys.append((spec["service_name"], candidate, spec.get("region"), "Consumption"))
    seen = set()
    queries = []
    for service, sku, region, price_type in keys:
        filter_text = build_price_filter(service, sku, region, price_type)
        if filter_text in seen:
            continue
        seen.add(filter_text)
        queries.append({"filter": filter_text, "url": _price_url(filter_text, currency)})
    return queries


def collect_price_pages(*chains):
    """Flatten fetched Retail Prices pages into de-duplicated rows.

    Each chain is the ordered list of page envelopes ({"Items": [...], "NextPageLink": ...})
    returned for one query. A chain whose last page still has a NextPageLink is incomplete.
    """

    items = []
    seen = set()
    warnings = []
    complete = True
    for index, chain in enumerate(chains):
        pages = chain if isinstance(chain, list) else [chain]
        if not pages:
            continue
        for page in pages:
            if not isinstance(page, dict):
                raise ValueError("price pages must be JSON objects")
            for row in _get(page, "Items", default=[]) or []:
                key = json.dumps(row, sort_keys=True, default=str)
                if key not in seen:
                    seen.add(key)
                    items.append(row)
        if _text(_get(pages[-1], "NextPageLink")):
            complete = False
            warnings.append(
                f"price query {index + 1} is incomplete: its last page still has a NextPageLink"
            )
    return {"items": items, "complete": complete, "warnings": warnings}


# --------------------------------------------------------------------------- plan parsers

def _spec(service_name, sku, region, *, quantity=1, os=None, **extra):
    spec = {
        "service_name": service_name,
        "sku": _text(sku) or None,
        "region": _region(region) or None,
        "quantity": quantity,
        "hours": HOURS_PER_MONTH,
    }
    if os:
        spec["os"] = os
    for key, value in extra.items():
        if value is not None:
            spec[key] = value
    return spec


def _vm_os(windows, license_type):
    if not windows:
        return "linux", None
    if _fold(license_type) in {"windows_server", "windows_client"}:
        return "linux", "Azure Hybrid Benefit license type set: priced at the Linux (compute-only) rate"
    return "windows", None


def _tf_specs(resource_type, values):
    """Return (specs, assumptions) for one Terraform resource state; specs None when unmapped."""

    if not isinstance(values, dict):
        return [], []
    location = values.get("location")
    assumptions = []
    if resource_type in {"azurerm_linux_virtual_machine", "azurerm_windows_virtual_machine"}:
        os, note = _vm_os(resource_type.startswith("azurerm_windows"), values.get("license_type"))
        return [_spec(VM_SERVICE, values.get("size"), location, os=os)], [note] if note else []
    if resource_type == "azurerm_virtual_machine":
        os, note = _vm_os(bool(values.get("os_profile_windows_config")), values.get("license_type"))
        return [_spec(VM_SERVICE, values.get("vm_size"), location, os=os)], [note] if note else []
    if resource_type in {"azurerm_linux_virtual_machine_scale_set",
                         "azurerm_windows_virtual_machine_scale_set"}:
        os, note = _vm_os(resource_type.startswith("azurerm_windows"), values.get("license_type"))
        quantity = _number(values.get("instances"), 0)
        spec = _spec(VM_SERVICE, values.get("sku"), location, quantity=quantity, os=os)
        return [spec], [note] if note else []
    if resource_type in {"azurerm_kubernetes_cluster", "azurerm_kubernetes_cluster_node_pool"}:
        if resource_type == "azurerm_kubernetes_cluster":
            pools = values.get("default_node_pool")
            assumptions.append("AKS control-plane tier and node OS disks are not priced")
        else:
            pools = [values]
        pools = pools if isinstance(pools, list) else [pools]
        specs = []
        for pool in pools:
            if not isinstance(pool, dict):
                continue
            quantity = _number(pool.get("node_count"))
            if quantity is None:
                quantity = _number(pool.get("min_count"), 0)
                assumptions.append(
                    f"node pool {pool.get('name') or '?'} autoscales: priced at min_count "
                    f"{quantity:g} (max_count {pool.get('max_count')})"
                )
            os = "windows" if _fold(pool.get("os_type")) == "windows" else "linux"
            component = pool.get("name") if resource_type == "azurerm_kubernetes_cluster" else None
            specs.append(_spec(VM_SERVICE, pool.get("vm_size"), location or values.get("location"),
                               quantity=quantity, os=os, component=component))
        return specs, assumptions
    return None, []


def parse_terraform_plan(plan):
    """Normalize `terraform show -json <planfile>` resource_changes into estimator changes."""

    if not isinstance(plan, dict):
        raise ValueError("plan must be the parsed `terraform show -json` object")
    changes = []
    for item in plan.get("resource_changes") or []:
        if _fold(item.get("mode")) == "data":
            continue
        actions = [_fold(a) for a in _get(item, "change", "actions", default=[]) or []]
        if "create" in actions and "delete" in actions:
            action = "replace"
        elif actions in (["create"], ["delete"], ["update"]):
            action = actions[0]
        else:
            continue  # no-op / read do not change cost
        change = _get(item, "change", default={})
        changes.extend(_change_lines(
            item.get("address") or item.get("name"),
            item.get("type"),
            action,
            None if action == "create" else _tf_specs(item.get("type"), change.get("before")),
            None if action == "delete" else _tf_specs(item.get("type"), change.get("after")),
            resource_id=_get(change, "before", "id"),
        ))
    return changes


def _arm_os(profile):
    windows = _fold(_get(profile, "storageProfile", "osDisk", "osType")) == "windows" or bool(
        _get(profile, "osProfile", "windowsConfiguration"))
    return _vm_os(windows, _get(profile, "licenseType"))


def _arm_specs(resource_type, state):
    """Return (specs, assumptions) for one what-if before/after state; specs None when unmapped."""

    if not isinstance(state, dict):
        return [], []
    kind = _fold(resource_type or _get(state, "type"))
    location = _get(state, "location")
    if kind == "microsoft.compute/virtualmachines":
        props = _get(state, "properties", default={})
        os, note = _arm_os(props)
        spec = _spec(VM_SERVICE, _get(props, "hardwareProfile", "vmSize"), location, os=os)
        return [spec], [note] if note else []
    if kind == "microsoft.compute/virtualmachinescalesets":
        os, note = _arm_os(_get(state, "properties", "virtualMachineProfile", default={}))
        spec = _spec(VM_SERVICE, _get(state, "sku", "name"), location,
                     quantity=_number(_get(state, "sku", "capacity"), 0), os=os)
        return [spec], [note] if note else []
    if kind == "microsoft.containerservice/managedclusters":
        specs, assumptions = [], ["AKS control-plane tier and node OS disks are not priced"]
        for pool in _get(state, "properties", "agentPoolProfiles", default=[]) or []:
            quantity = _number(_get(pool, "count"))
            if quantity is None:
                quantity = _number(_get(pool, "minCount"), 0)
                assumptions.append(
                    f"node pool {_get(pool, 'name') or '?'} autoscales: priced at minCount {quantity:g}")
            os = "windows" if _fold(_get(pool, "osType")) == "windows" else "linux"
            specs.append(_spec(VM_SERVICE, _get(pool, "vmSize"), location, quantity=quantity, os=os,
                               component=_get(pool, "name")))
        return specs, assumptions
    return None, []


def parse_what_if(what_if):
    """Normalize Bicep/ARM what-if JSON (`--no-pretty-print -o json`) into estimator changes."""

    if not isinstance(what_if, dict):
        raise ValueError("what_if must be the parsed what-if JSON object")
    action_map = {"create": "create", "delete": "delete", "modify": "update", "deploy": "update"}
    changes = []
    for item in _get(what_if, "changes", default=[]) or []:
        action = action_map.get(_fold(_get(item, "changeType")))
        if action is None:
            continue  # NoChange / Ignore / Unsupported do not change cost
        before = _get(item, "before")
        after = _get(item, "after")
        resource_type = _get(after or {}, "type") or _get(before or {}, "type")
        changes.extend(_change_lines(
            _get(item, "resourceId"),
            resource_type,
            action,
            None if action == "create" else _arm_specs(resource_type, before),
            None if action == "delete" else _arm_specs(resource_type, after),
            resource_id=_get(item, "resourceId"),
        ))
    return changes


def _list_spec(entry):
    if not isinstance(entry, dict):
        return None
    spec = {key: entry[key] for key in _SPEC_FIELDS if entry.get(key) is not None}
    if "region" in spec:
        spec["region"] = _region(spec["region"])
    spec.setdefault("quantity", 1)
    spec.setdefault("hours", HOURS_PER_MONTH)
    return spec


def normalize_resource_list(items):
    """Normalize a simple resource list into estimator changes.

    Each item: {"name", "service_name", "sku" (armSkuName), "region", "quantity"=1, "hours"=730,
    optional "os" (linux|windows), "meter_name", "product_name", "monthly_usage", "action"
    (create|update|replace|delete; inferred), and optional "before" with the same fields}.
    """

    changes = []
    for index, item in enumerate(items or []):
        if not isinstance(item, dict):
            raise ValueError("resource list entries must be objects")
        before = _list_spec(item.get("before"))
        after = _list_spec(item)
        action = _fold(item.get("action")) or ("update" if before else "create")
        if action not in {"create", "update", "replace", "delete"}:
            raise ValueError(f"unsupported action {item.get('action')!r}")
        if action == "delete":
            before, after = before or after, None
        changes.append({
            "address": item.get("name") or item.get("id") or f"item[{index}]",
            "resource_id": item.get("id"),
            "resource_type": item.get("resource_type") or item.get("service_name"),
            "action": action,
            "before": before,
            "after": after,
            "assumptions": [],
            "single_line": True,
        })
    return changes


def _change_lines(address, resource_type, action, before_result, after_result, resource_id=None):
    """Pair before/after specs into estimator lines (one per priced component)."""

    if any(result is not None and result[0] is None for result in (before_result, after_result)):
        return [{"address": address, "resource_id": resource_id,
                 "resource_type": resource_type, "action": action,
                 "before": None, "after": None, "assumptions": [], "unmapped": True,
                 "single_line": True}]
    before_specs, before_notes = before_result or ([], [])
    after_specs, after_notes = after_result or ([], [])
    before_by = {s.get("component"): s for s in before_specs}
    after_by = {s.get("component"): s for s in after_specs}
    components = list(dict.fromkeys([*before_by, *after_by])) or [None]
    notes = list(dict.fromkeys(note for note in before_notes + after_notes if note))
    return [{
        "address": address if component is None else f"{address}[{component}]",
        "resource_id": resource_id,
        "resource_type": resource_type,
        "action": action,
        "before": before_by.get(component),
        "after": after_by.get(component),
        "assumptions": list(notes),
        "single_line": components == [None],
    } for component in components]


# --------------------------------------------------------------------------- pricing

def parse_unit(unit_of_measure):
    """Parse a Retail Prices unitOfMeasure into (multiplier, kind: hour|day|month|other)."""

    match = re.match(r"^\s*([\d.,]+)\s*([KkMm](?![A-Za-z]))?\s*/?\s*(.*)$", _text(unit_of_measure))
    if not match:
        return 1.0, "other"
    multiplier = float(match.group(1).replace(",", "")) or 1.0
    if match.group(2):
        multiplier *= 1_000 if match.group(2).lower() == "k" else 1_000_000
    rest = _fold(match.group(3)).strip("/ ")
    if rest in _HOUR_UNITS:
        return multiplier, "hour"
    if rest in _DAY_UNITS:
        return multiplier, "day"
    if rest in _MONTH_UNITS:
        return multiplier, "month"
    return multiplier, "other"


def _row_matches(row, spec, *, price_type, region=True, sku=None):
    if _fold(_get(row, "type")) != _fold(price_type):
        return False
    if _fold(_get(row, "serviceName")) != _fold(spec.get("service_name")):
        return False
    if _fold(_get(row, "armSkuName")) != _fold(sku or spec.get("sku")):
        return False
    if region and _region(_get(row, "armRegionName")) != _region(spec.get("region")):
        return False
    if _number(_get(row, "tierMinimumUnits"), 0) != 0:
        return False
    meter_text = f"{_fold(_get(row, 'meterName'))} {_fold(_get(row, 'skuName'))}"
    if any(marker in meter_text for marker in _EXCLUDED_METER_MARKERS):
        return False
    if spec.get("meter_name") and _fold(_get(row, "meterName")) != _fold(spec["meter_name"]):
        return False
    if spec.get("product_name") and _fold(_get(row, "productName")) != _fold(spec["product_name"]):
        return False
    if price_type == "Consumption" and _fold(spec.get("service_name")) == _fold(VM_SERVICE):
        windows_meter = "windows" in _fold(_get(row, "productName"))
        if windows_meter != (_fold(spec.get("os")) == "windows"):
            return False
    return True


def _latest_per_meter(rows):
    """Keep primary-region rows when flagged, then the latest effective row per meter."""

    if any(_get(row, "isPrimaryMeterRegion") is True for row in rows):
        rows = [row for row in rows if _get(row, "isPrimaryMeterRegion") is not False]
    latest = {}
    for row in rows:
        key = (_text(_get(row, "meterId")) or _text(_get(row, "skuId")),
               _fold(_get(row, "armRegionName")), _fold(_get(row, "reservationTerm")))
        current = latest.get(key)
        if current is None or _text(_get(row, "effectiveStartDate")) > _text(
                _get(current, "effectiveStartDate")):
            latest[key] = row
    return list(latest.values())


def _unique_row(rows):
    """Return (row, None) when exactly one price matches, else (None, reason). Never guesses."""

    rows = _latest_per_meter(rows)
    if not rows:
        return None, "no matching retail price row"
    prices = {_price(row) for row in rows}
    units = {_fold(_get(row, "unitOfMeasure")) for row in rows}
    if len(prices) > 1 or len(units) > 1:
        names = sorted({_text(_get(row, "meterName")) or "?" for row in rows})
        return None, ("ambiguous: several retail meters match (" + ", ".join(names)
                      + "); add meter_name or product_name to the line")
    return rows[0], None


def _monthly_from_row(row, spec):
    """Monthly cost for one consumption row and spec -> (monthly, reason)."""

    price = _price(row)
    if price is None:
        return None, "retail price row has no retailPrice"
    multiplier, kind = parse_unit(_get(row, "unitOfMeasure"))
    per_unit = price / multiplier
    quantity = _number(spec.get("quantity"), 1)
    hours = _number(spec.get("hours"), HOURS_PER_MONTH)
    if kind == "hour":
        return per_unit * hours * quantity, None
    if kind == "day":
        return per_unit * (hours / 24) * quantity, None
    if kind == "month":
        return per_unit * (hours / HOURS_PER_MONTH) * quantity, None
    usage = _number(spec.get("monthly_usage"))
    if usage is None:
        return None, (f"usage-based meter (unit '{_text(_get(row, 'unitOfMeasure'))}'); "
                      "supply monthly_usage to price it")
    return per_unit * usage * quantity, None


def _validate_spec(spec):
    hours = _number(spec.get("hours"), HOURS_PER_MONTH)
    if not 0 <= hours <= MAX_HOURS_PER_MONTH:
        raise ValueError(f"hours must be between 0 and {MAX_HOURS_PER_MONTH}, got {hours:g}")
    if _number(spec.get("quantity"), 1) < 0:
        raise ValueError("quantity must be non-negative")


def _price_spec(spec, rows):
    """Price one before/after spec -> (result dict, (row, monthly) or None)."""

    _validate_spec(spec)
    result = {key: spec[key] for key in _SPEC_FIELDS + ("component",) if key in spec}
    if not spec.get("service_name") or not spec.get("sku") or not spec.get("region"):
        result.update(monthly=None, reason="service_name, sku, and region are required to price")
        return result, None
    row, reason = _unique_row(
        [row for row in rows if _row_matches(row, spec, price_type="Consumption")])
    if row is None:
        result.update(monthly=None, reason=reason)
        return result, None
    monthly, reason = _monthly_from_row(row, spec)
    result.update(
        monthly=_round(monthly),
        reason=reason,
        unit_price=_price(row),
        unit_of_measure=_get(row, "unitOfMeasure"),
        meter_id=_get(row, "meterId"),
        meter_name=_get(row, "meterName"),
        product_name=_get(row, "productName"),
        effective_start_date=_get(row, "effectiveStartDate"),
    )
    return result, (None if monthly is None else (row, monthly))


def _term_years(term):
    match = re.match(r"^\s*(\d+)", _text(term))
    return int(match.group(1)) if match else None


def _option(kind, term, monthly, on_demand_monthly, note):
    savings = on_demand_monthly - monthly
    return {
        "kind": kind,
        "term": term,
        "monthly": _round(monthly),
        "monthly_savings_vs_on_demand": _round(savings),
        "savings_pct": round(savings / on_demand_monthly * 100, 1),
        "note": note,
    }


def _commitment_options(spec, row, on_demand_monthly, rows):
    multiplier, kind = parse_unit(_get(row, "unitOfMeasure"))
    if kind != "hour" or not on_demand_monthly:
        return [], []
    quantity = _number(spec.get("quantity"), 1)
    hours = _number(spec.get("hours"), HOURS_PER_MONTH)
    options, warnings = [], []
    for plan in _get(row, "savingsPlan", default=[]) or []:
        price = _price(plan)
        if price is None:
            continue
        options.append(_option(
            "savings_plan", _get(plan, "term"), price / multiplier * hours * quantity,
            on_demand_monthly, "savings-plan rate on covered usage; assumes the hourly commitment is fully used"))
    by_term = {}
    for reservation in _latest_per_meter(
            [r for r in rows if _row_matches(r, spec, price_type="Reservation")]):
        by_term.setdefault(_text(_get(reservation, "reservationTerm")), []).append(reservation)
    for term, term_rows in sorted(by_term.items()):
        prices = {_price(r) for r in term_rows}
        years = _term_years(term)
        if len(prices) != 1 or not years or None in prices:
            warnings.append(
                f"reservation price for {spec.get('sku')} ({term or 'unknown term'}) is ambiguous; skipped")
            continue
        # Reservation rows carry the whole-term price per instance even though the unit says "1 Hour".
        monthly = prices.pop() / (years * 12) * quantity
        options.append(_option(
            "reservation", term, monthly, on_demand_monthly,
            "term price spread monthly; billed whether or not the resource runs"))
    options.sort(key=lambda o: (o["monthly"], o["kind"], _text(o["term"])))
    return options, warnings


def _alternatives(spec, on_demand_monthly, rows, alternative_skus, min_savings_pct):
    if not on_demand_monthly:
        return []
    found = []
    by_region = {}
    for row in rows:
        region = _region(_get(row, "armRegionName"))
        if region != _region(spec.get("region")) and _row_matches(
                row, spec, price_type="Consumption", region=False):
            by_region.setdefault(region, []).append(row)
    for region, candidates in by_region.items():
        row, _ = _unique_row(candidates)
        if row is not None:
            found.append(("region", region, spec.get("sku"), _monthly_from_row(row, spec)[0]))
    for sku in alternative_skus.get(_fold(spec.get("sku")), ()):
        row, _ = _unique_row(
            [r for r in rows if _row_matches(r, spec, price_type="Consumption", sku=sku)])
        if row is not None:
            found.append(("sku", spec.get("region"), sku, _monthly_from_row(row, spec)[0]))
    results = []
    for kind, region, sku, monthly in found:
        if monthly is None:
            continue
        savings = on_demand_monthly - monthly
        pct = savings / on_demand_monthly * 100
        if pct < min_savings_pct:
            continue
        results.append({
            "kind": kind,
            "region": region,
            "sku": sku,
            "monthly": _round(monthly),
            "monthly_savings": _round(savings),
            "savings_pct": round(pct, 1),
            "caveat": ("check data residency, latency, and service availability before moving region"
                       if kind == "region" else
                       "check vCPU, memory, disk, and feature parity before changing SKU"),
        })
    results.sort(key=lambda a: (-a["monthly_savings"], a["kind"], a["region"] or "", a["sku"] or ""))
    return results[:3]


def _current_cost(current_costs, *keys):
    """Case-insensitive lookup of the actual run-rate by resource id, then address."""

    folded = {_fold(key): value for key, value in (current_costs or {}).items()}
    for key in keys:
        if key and _fold(key) in folded:
            return _number(folded[_fold(key)])
    return None


def _currency(rows, requested):
    codes = {_text(_get(row, "currencyCode")).upper() for row in rows if _get(row, "currencyCode")}
    if len(codes) > 1:
        raise ValueError(f"price rows mix currencies {sorted(codes)}; fetch one currencyCode")
    if requested and codes and requested.upper() not in codes:
        raise ValueError(f"price rows are in {next(iter(codes))}, not requested {requested.upper()}")
    return next(iter(codes)) if codes else (requested or "USD").upper()


def estimate(changes, price_rows, *, current_costs=None, currency=None, alternative_skus=None,
             min_savings_pct=5.0, price_data_complete=True):
    """Estimate monthly cost and delta for normalized `changes` using fetched `price_rows`.

    changes:          output of parse_terraform_plan / parse_what_if / normalize_resource_list.
    price_rows:       Retail Prices API Items (e.g. collect_price_pages(...)["items"]).
    current_costs:    optional {resourceId or address: trailing ~30-day amortized cost} from
                      UsageDetails (costs_by_resource). Used as the before baseline when present.
    alternative_skus: optional {current armSkuName: [candidate armSkuNames]} to compare in-region.
    price_data_complete: pass collect_price_pages(...)["complete"].
    """

    rows = [row for row in price_rows or [] if isinstance(row, dict)]
    currency = _currency(rows, currency)
    alternative_skus = {_fold(k): list(v) for k, v in (alternative_skus or {}).items()}
    lines, warnings = [], []
    if not price_data_complete:
        warnings.append("price data is incomplete (a NextPageLink was not followed); "
                        "unknown lines may be priceable")
    for change in changes or []:
        action = change.get("action")
        line = {
            "address": change.get("address"),
            "resource_id": change.get("resource_id"),
            "resource_type": change.get("resource_type"),
            "action": action,
            "assumptions": list(change.get("assumptions") or []),
            "before": None,
            "after": None,
            "current_run_rate": None,
            "baseline_source": None,
            "delta_monthly": None,
            "commitment_options": [],
            "alternatives": [],
        }
        if change.get("unmapped"):
            line.update(status="unmapped",
                        reason=("resource type is not mapped for automatic pricing; price it as a "
                                "resource-list line with service_name, sku, and region"))
            lines.append(line)
            continue
        after_monthly = 0.0 if action == "delete" else None
        if change.get("after"):
            line["after"], matched = _price_spec(change["after"], rows)
            after_monthly = line["after"]["monthly"]
            if matched is not None:
                row, monthly = matched
                options, option_warnings = _commitment_options(change["after"], row, monthly, rows)
                line["commitment_options"] = options
                warnings.extend(option_warnings)
                line["alternatives"] = _alternatives(change["after"], monthly, rows,
                                                     alternative_skus, min_savings_pct)
        baseline = 0.0 if action == "create" else None
        if change.get("before"):
            line["before"], _ = _price_spec(change["before"], rows)
            baseline = line["before"]["monthly"]
            line["baseline_source"] = "list_price" if baseline is not None else None
        if action != "create" and change.get("single_line"):
            current = _current_cost(current_costs, change.get("resource_id"), change.get("address"))
            if current is not None:
                line["current_run_rate"] = _round(current)
                # The after-state is a list price. Subtracting a discounted or reserved actual
                # run-rate from it invents an increase for a change that costs nothing (a tag
                # edit, a same-SKU replace). When the before-state has a list price too, the
                # delta is the list-price change; the run-rate is the baseline only for a
                # delete or when the before-state cannot be priced.
                if action == "delete" or baseline is None:
                    baseline = current
                    line["baseline_source"] = "usage_details"
        if after_monthly is not None and baseline is not None:
            line["delta_monthly"] = _round(after_monthly - baseline)
        line["status"] = "priced" if line["delta_monthly"] is not None else "unknown"
        if line["status"] == "unknown":
            reasons = [side["reason"] for side in (line["after"], line["before"])
                       if side and side.get("reason")]
            line["reason"] = "; ".join(reasons) or "no before-state price or current run-rate"
        lines.append(line)

    priced = [line for line in lines if line["status"] == "priced"]
    unknown_count = sum(line["status"] == "unknown" for line in lines)
    unmapped_count = sum(line["status"] == "unmapped" for line in lines)
    new_monthly = sum(line["after"]["monthly"] for line in priced
                      if line["after"] and line["after"].get("monthly") is not None)
    best_commitment = sum(max([o["monthly_savings_vs_on_demand"] for o in line["commitment_options"]]
                              + [0]) for line in priced)
    best_alternative = sum(max([a["monthly_savings"] for a in line["alternatives"]] + [0])
                           for line in priced)
    order = {"priced": 0, "unknown": 1, "unmapped": 2}
    lines.sort(key=lambda line: (order[line["status"]], -abs(line["delta_monthly"] or 0),
                                 _text(line["address"])))
    return {
        "currency": currency,
        "hours_per_month": HOURS_PER_MONTH,
        "headline": {
            "line_count": len(lines),
            "priced_count": len(priced),
            "unknown_count": unknown_count,
            "unmapped_count": unmapped_count,
            "complete": unknown_count == 0 and unmapped_count == 0 and bool(price_data_complete),
            "monthly_estimate_after_change": _round(new_monthly),
            "monthly_delta": _round(sum(line["delta_monthly"] for line in priced)),
            "commitment_awareness_monthly_savings": _round(best_commitment),
            "alternative_monthly_savings": _round(best_alternative),
        },
        "lines": lines,
        "warnings": list(dict.fromkeys(warnings)),
        "disclaimer": ("Retail list prices from the Azure Retail Prices API, before negotiated "
                       "EA/MCA discounts, credits, and taxes; unknown and unmapped lines are not "
                       "included. Commitment and alternative figures are for awareness only and "
                       "are not subtracted from the estimate."),
    }
