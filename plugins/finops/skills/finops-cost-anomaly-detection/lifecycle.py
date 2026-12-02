"""Anomaly lifecycle tracker for the FinOps SRE Agent pack (skill: finops-cost-anomaly-detection).

FinOps Framework "Anomaly management" covers detection -> notification -> analysis (root cause)
-> resolution. `detect.py` finds anomalies for one analyzed day; this module joins them with the
anomaly records the agent persisted on earlier runs and returns updated records, a status per
anomaly, and lifecycle KPIs. Pure and dependency-free: no Azure calls, no I/O. The caller loads
the prior records (agent memory) and persists the returned `records` for the next run.

Prior / returned record shape (JSON-serializable; unknown keys are preserved):
    {
        "id": "anom-1a2b3c4d5e6f",         # stable episode id
        "scope": "/subscriptions/...",      # effective scope the anomaly was detected in
        "dimension": "resourceId", "value": "/subscriptions/.../vm1", "direction": "up",
        "kind": "spike", "started_on": "2026-07-12", "first_seen": "2026-07-14",
        "last_seen": "2026-07-14", "detected_at": "2026-07-15T06:00:00Z",
        "acknowledged_at": None, "root_cause": None, "root_caused_at": None,
        "resolved_at": None, "resolution": None,         # "manual" | "cleared"
        "incident_id": None, "thread_id": None,          # SRE Agent incident / thread link
        ...
    }
The agent sets `acknowledged_at`, `root_cause`/`root_caused_at`, `resolved_at` (and optionally
`incident_id`/`thread_id`) when a person acknowledges, explains, or closes the anomaly; this
module never invents them, except auto-clearing (see `track_lifecycle`).
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone

STATUSES = ("new", "open", "acknowledged", "root_caused", "resolved", "recurring")
UNRESOLVED = ("new", "open", "acknowledged", "root_caused", "recurring")

_LIFECYCLE_KEYS = (
    "id", "scope", "dimension", "value", "direction", "kind", "status", "active",
    "started_on", "first_seen", "last_seen", "detected_at", "acknowledged_at", "root_cause",
    "root_caused_at", "resolved_at", "resolution", "incident_id", "thread_id", "recurrence_of",
    "recurrence_count", "days_detected", "current_usd", "latest_impact_usd", "peak_impact_usd",
    "cumulative_impact_usd", "age_days", "days_since_last_seen", "time_to_detect_hours",
    "time_to_acknowledge_hours", "time_to_root_cause_hours", "time_to_resolve_hours",
    "resolved_this_run", "next_action",
)


def _parse_date(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _parse_dt(value):
    """ISO timestamp (or date) -> aware UTC datetime; date-only values mean 00:00 UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, time.min)
    else:
        text = str(value).strip()
        if len(text) <= 10:
            dt = datetime.combine(date.fromisoformat(text), time.min)
        else:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def _hours(start, end):
    if start is None or end is None:
        return None
    return round(max(0.0, (end - start).total_seconds() / 3600.0), 1)


def _norm(value):
    return str(value if value is not None else "").strip().casefold()


def _direction(anomaly):
    direction = _norm(anomaly.get("direction"))
    if direction in ("up", "down"):
        return direction
    return "down" if _norm(anomaly.get("kind")) == "drop" else "up"


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def fingerprint(anomaly, scope=""):
    """Identity of an anomaly signal, independent of the day: scope|dimension|value|direction.

    Direction (not kind) is used because a `new_spend` signal becomes a `spike` once it has history.
    ARM ids and names are compared case-insensitively.
    """
    return "|".join(
        (_norm(anomaly.get("scope", scope)), _norm(anomaly.get("dimension")),
         _norm(anomaly.get("value")), _direction(anomaly))
    )


def anomaly_id(anomaly, scope="", started_on=None):
    """Stable episode id: hash of the fingerprint plus the episode start date."""
    start = _parse_date(started_on or anomaly.get("started_on") or anomaly.get("date"))
    key = f"{fingerprint(anomaly, scope)}|{start.isoformat() if start else ''}"
    return "anom-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _started_on(anomaly):
    day = _parse_date(anomaly.get("date"))
    return day - timedelta(days=2) if anomaly.get("sustained") else day


def _flag_status(record):
    if record.get("resolved_at"):
        return "resolved"
    if record.get("root_cause") or record.get("root_caused_at"):
        return "root_caused"
    if record.get("acknowledged_at"):
        return "acknowledged"
    return "open"


def _resolved_day(record):
    return _parse_date(record.get("resolved_at")) or _parse_date(record.get("last_seen"))


def track_lifecycle(
    detections,
    prior_records=None,
    *,
    scope: str = "",
    today=None,
    now=None,
    clear_after_days=3,
    recurrence_window_days: int = 30,
    ack_sla_hours: float = 24.0,
    retain_days: int = 90,
):
    """Join today's `detect_anomalies` output with prior anomaly records.

    detections      detect_anomalies() list for one effective scope and analyzed day
    prior_records   records returned by the previous run (any scope; other scopes pass through)
    scope           effective scope of this run (part of the id; keeps scopes separate)
    today           analyzed day (default: latest detection date, else `now`'s date)
    now             run time (default: current UTC time); stamps `detected_at` on new episodes
    clear_after_days  an unresolved episode not re-detected for this many days is resolved with
                    `resolution: "cleared"` and `resolved_at` = the day after it was last seen
                    (None disables auto-clearing)
    recurrence_window_days  a signal resolved within this window that fires again is `recurring`
    ack_sla_hours   an `open` episode older than this gets `next_action: "escalate"`
    retain_days     resolved in-scope records older than this are dropped from `records`

    Status: new (first detection) / recurring (fires again after a recent resolution) / open /
    acknowledged / root_caused (from the agent-recorded timestamps) / resolved. Re-running for the
    same analyzed day is idempotent: impact and day counters only advance on a later day.

    Returns {"date", "scope", "records", "anomalies", "summary"}; see SKILL.md for field details.
    """
    now = _parse_dt(now) if now is not None else datetime.now(timezone.utc)
    detections = list(detections or [])
    if today is not None:
        today = _parse_date(today)
    else:
        days = [_parse_date(a.get("date")) for a in detections if a.get("date")]
        today = max(days) if days else now.date()
    scope_key = _norm(scope)

    passthrough, in_scope = [], []
    for record in prior_records or []:
        (in_scope if _norm(record.get("scope")) == scope_key else passthrough).append(dict(record))

    # Latest episode per fingerprint (prior records are the memory of earlier runs).
    latest = {}
    for record in in_scope:
        fp = fingerprint(record, scope)
        best = latest.get(fp)
        if best is None or (_parse_date(record.get("first_seen")) or date.min) >= (
            _parse_date(best.get("first_seen")) or date.min
        ):
            latest[fp] = record

    touched = set()
    annotated = []
    new_records = []
    for anomaly in detections:
        fp = fingerprint(anomaly, scope)
        day = _parse_date(anomaly.get("date")) or today
        impact = round(_num(anomaly.get("impact_usd")), 2)
        prior = latest.get(fp)
        record = None
        if prior is not None and _flag_status(prior) != "resolved":
            record = prior
            last_seen = _parse_date(record.get("last_seen"))
            if last_seen is None or day > last_seen:
                record["days_detected"] = int(record.get("days_detected") or 0) + 1
                record["cumulative_impact_usd"] = round(
                    _num(record.get("cumulative_impact_usd")) + impact, 2)
                record["last_seen"] = day.isoformat()
            if last_seen is None or day >= last_seen:
                record["kind"] = anomaly.get("kind", record.get("kind"))
                record["current_usd"] = anomaly.get("current_usd")
                record["latest_impact_usd"] = impact
                record["peak_impact_usd"] = round(max(_num(record.get("peak_impact_usd")), impact), 2)
            record["_status"] = record.get("_status") or _flag_status(record)
        elif prior is not None and day <= (_parse_date(prior.get("last_seen")) or date.min):
            record = prior  # same observation that was already resolved: no new episode
        else:
            recurring = (
                prior is not None
                and (today - _resolved_day(prior)).days <= recurrence_window_days
            )
            started = _started_on(anomaly) or day
            record = {
                "id": anomaly_id(anomaly, scope, started),
                "scope": scope,
                "dimension": anomaly.get("dimension"),
                "value": anomaly.get("value"),
                "direction": _direction(anomaly),
                "kind": anomaly.get("kind"),
                "started_on": started.isoformat(),
                "first_seen": day.isoformat(),
                "last_seen": day.isoformat(),
                "detected_at": _iso(now),
                "acknowledged_at": None,
                "root_cause": None,
                "root_caused_at": None,
                "resolved_at": None,
                "resolution": None,
                "incident_id": None,
                "thread_id": None,
                "recurrence_of": prior.get("id") if recurring else None,
                "recurrence_count": (int(prior.get("recurrence_count") or 0) + 1) if recurring else 0,
                "days_detected": 1,
                "current_usd": anomaly.get("current_usd"),
                "latest_impact_usd": impact,
                "peak_impact_usd": impact,
                "cumulative_impact_usd": impact,
                "_status": "recurring" if recurring else "new",
            }
            latest[fp] = record
            new_records.append(record)
        record["active"] = True
        touched.add(id(record))
        annotated.append({**anomaly, "anomaly_id": record["id"]})

    records = []
    for record in in_scope + new_records:
        if any(r is record for r in records):
            continue
        status = record.pop("_status", None)
        if id(record) not in touched:
            record["active"] = False
            status = _flag_status(record)
        if status in (None, "open", "acknowledged", "root_caused"):
            status = _flag_status(record)
        record["resolved_this_run"] = False
        last_seen = _parse_date(record.get("last_seen"))
        if (
            status != "resolved" and not record["active"] and clear_after_days is not None
            and last_seen is not None and (today - last_seen).days >= clear_after_days
        ):
            record["resolved_at"] = _iso(datetime.combine(last_seen + timedelta(days=1), time.min,
                                                          tzinfo=timezone.utc))
            record["resolution"] = "cleared"
            record["resolved_this_run"] = True
            status = "resolved"
        elif status == "resolved" and not record.get("resolution"):
            record["resolution"] = "manual"
        record["status"] = status
        _derive(record, today, now, ack_sla_hours)
        if status == "resolved" and not record["resolved_this_run"]:
            resolved_day = _resolved_day(record)
            if resolved_day is not None and (today - resolved_day).days > retain_days:
                continue
        records.append(record)

    for item in annotated:
        match = next((r for r in records if r["id"] == item["anomaly_id"]), None)
        item["lifecycle_status"] = match["status"] if match else "resolved"

    records.sort(key=lambda r: (r["status"] == "resolved", -_num(r.get("cumulative_impact_usd")),
                                r["id"]))
    summary = _summarize(records, today)
    ordered = [{k: r.get(k) for k in _LIFECYCLE_KEYS} | {k: v for k, v in r.items()
                                                       if k not in _LIFECYCLE_KEYS}
               for r in records]
    return {
        "date": today.isoformat(),
        "scope": scope,
        "records": ordered + passthrough,
        "anomalies": annotated,
        "summary": summary,
    }


def _derive(record, today, now, ack_sla_hours):
    started = _parse_date(record.get("started_on"))
    last_seen = _parse_date(record.get("last_seen"))
    detected = _parse_dt(record.get("detected_at"))
    acked = _parse_dt(record.get("acknowledged_at"))
    rooted = _parse_dt(record.get("root_caused_at"))
    resolved = _parse_dt(record.get("resolved_at"))
    end_day = resolved.date() if resolved and record["status"] == "resolved" else today
    record["age_days"] = (end_day - started).days if started else None
    record["days_since_last_seen"] = (today - last_seen).days if last_seen else None
    record["time_to_detect_hours"] = _hours(_parse_dt(started), detected) if started else None
    record["time_to_acknowledge_hours"] = _hours(detected, acked)
    record["time_to_root_cause_hours"] = _hours(detected, rooted)
    record["time_to_resolve_hours"] = _hours(detected, resolved)
    status = record["status"]
    if status in ("new", "recurring"):
        action = "notify"
    elif status == "open":
        waited = _hours(detected, now)
        action = "escalate" if waited is not None and waited >= ack_sla_hours else "acknowledge"
    elif status == "acknowledged":
        action = "find_root_cause"
    elif status == "root_caused":
        action = "resolve"
    elif record["resolved_this_run"]:
        action = "close_incident" if record.get("incident_id") else "confirm_resolution"
    else:
        action = None
    record["next_action"] = action


def _mean(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 1) if values else None


def _summarize(records, today):
    counts = {s: 0 for s in STATUSES}
    for r in records:
        counts[r["status"]] += 1
    unresolved = [r for r in records if r["status"] in UNRESOLVED]
    # Cost of unresolved increases. The same spike is usually reported on several dimensions
    # (meter category, resource group, resource), so -- as in finops-kpi-scorecard's
    # anomaly_impact_pct -- sum within each dimension and keep the largest dimension.
    per_dim = defaultdict(float)
    for r in unresolved:
        if r.get("direction") == "up":
            per_dim[r.get("dimension")] += _num(r.get("cumulative_impact_usd"))
    resolved = [r for r in records if r["status"] == "resolved"]
    acked = [r for r in records if r.get("acknowledged_at") or r.get("root_cause")
             or r.get("root_caused_at") or r.get("resolution") == "manual"]
    rooted = [r for r in records if r.get("root_cause") or r.get("root_caused_at")]
    total = len(records)
    ages = [r["age_days"] for r in unresolved if r.get("age_days") is not None]
    return {
        "date": today.isoformat(),
        "total": total,
        "status_counts": counts,
        "active_count": sum(1 for r in records if r.get("active")),
        "unresolved_count": len(unresolved),
        "unresolved_increase_count": sum(1 for r in unresolved if r.get("direction") == "up"),
        "unresolved_impact_usd": round(max(per_dim.values()), 2) if per_dim else 0.0,
        "new_this_run": counts["new"] + counts["recurring"],
        "resolved_this_run": sum(1 for r in records if r.get("resolved_this_run")),
        "cleared_count": sum(1 for r in resolved if r.get("resolution") == "cleared"),
        "recurring_count": sum(1 for r in records if r.get("recurrence_of")),
        "oldest_unresolved_age_days": max(ages) if ages else None,
        "mean_time_to_detect_hours": _mean(r.get("time_to_detect_hours") for r in records),
        "mean_time_to_acknowledge_hours": _mean(r.get("time_to_acknowledge_hours") for r in records),
        # Manual resolutions only: an auto-cleared blip often ends before it is even detected.
        "mean_time_to_resolve_hours": _mean(r.get("time_to_resolve_hours") for r in resolved
                                            if r.get("resolution") == "manual"),
        "pct_acknowledged": round(100.0 * len(acked) / total, 1) if total else None,
        "pct_with_root_cause": round(100.0 * len(rooted) / total, 1) if total else None,
    }
