"""Deterministic CSP-compliant static HTML renderer for FinOps reports."""

import html
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from string import Template


_CSP = """default-src 'none';
script-src 'self' 'nonce-{REPORT_NONCE}' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com https://unpkg.com https://esm.sh;
style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net https://cdnjs.cloudflare.com;
font-src 'self' data: https://fonts.gstatic.com https://cdn.jsdelivr.net https://cdnjs.cloudflare.com;
img-src 'self' data: blob: https:;
connect-src 'self';"""

_CHART_JS = (
    '<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js" '
    'integrity="sha384-vsrfeLOOY6KuIYKDlmVH5UiBmgIdB1oEf7p01YgWHuqmOHfZr374+odEv96n9tNC" '
    'crossorigin="anonymous"></script>'
)

_TONES = {"neutral", "good", "warning", "critical"}
_TONE_LABELS = {"good": "Good", "warning": "Watch", "critical": "Action"}
_VALUE_FORMATS = {"currency", "percent", "number"}
_WIDTHS = {"full", "half"}

# Fluent 2 / Azure palette. Foreground colors meet WCAG AA (>= 4.5:1) on white and on
# their tinted backgrounds; tests/test_report_renderer.py guards these pairs.
PALETTE = {
    "brand": "#0f6cbd",
    "brand_dark": "#0c3b5e",
    "ink": "#0a2540",
    "text": "#1f2328",
    "muted": "#57606a",
    "border": "#dde1e6",
    "rule": "#eef0f3",
    "canvas": "#f4f6f9",
    "good": "#0e700e",
    "good_bg": "#f1faf1",
    "warning": "#8a3707",
    "warning_bg": "#fff9f5",
    "critical": "#b10e1c",
    "critical_bg": "#fdf3f4",
    "neutral": "#57606a",
    "neutral_bg": "#f4f6f9",
    "info_bg": "#ebf3fc",
}

# Chart fills. Warning and neutral marks use a lighter fill than the matching text tone,
# so charts and their HTML legends must both read from this table, never from PALETTE.
CHART_PALETTE = {
    "brand": PALETTE["brand"],
    "ink": PALETTE["ink"],
    "good": PALETTE["good"],
    "warning": "#da3b01",
    "critical": PALETTE["critical"],
    "neutral": "#8a8886",
    "grid": PALETTE["rule"],
    "text": PALETTE["muted"],
}

# Categorical series colors shared by charts and their HTML legends.
SERIES = ["#0f6cbd", "#5c2e91", "#038387", "#ca5010", "#4f6bed", "#8764b8", "#00b7c3", "#c239b3"]

# Whole-cell status words rendered as badges. Text is kept verbatim; only the
# visual treatment changes, and color is never the only signal.
_BADGES = {
    "critical": {"fail", "failed", "over", "over budget", "forecast over", "critical",
                 "high", "sev0", "sev1", "breach"},
    "warning": {"warn", "warning", "at risk", "review", "verify first", "verify",
                "medium", "sev2", "partial", "needs review"},
    "good": {"pass", "passed", "on track", "complete", "validated", "ok", "healthy"},
    "neutral": {"unknown", "low", "sev3", "sev4", "unavailable", "n/a", "info"},
}
_BADGE_TONE = {word: tone for tone, words in _BADGES.items() for word in words}

_VISIBLE_ROWS = 15
_COLLAPSE_AFTER = 20

_NUMERIC_CELL = re.compile(r"^(?:[≥≤<>]\s?)?[-+]?[$€£]?[-+]?[\d.,]+\s?(%|[A-Z]{3}|AAU)?$")
_CELL_NUMBER = re.compile(r"[-+]?[$€£]?[-+]?(\d[\d,]*(?:\.\d+)?|\.\d+)")
_SNAKE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)+$")
_ARM_ID = re.compile(
    r"^/subscriptions/[^/\s]+/resourceGroups/(?P<rg>[^/\s]+)/providers/"
    r"(?P<type>[^/\s]+/[^/\s]+)(?:/[^/\s]+)*/(?P<name>[^/\s]+)$",
    re.IGNORECASE,
)


def _escape(value):
    return html.escape(str(value if value is not None else ""), quote=True)


def _list(value, field):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array")
    return value


def _required_text(model, field):
    value = str(model.get(field) or "").strip()
    if not value:
        raise ValueError(f"{field} is required")
    return value


def _is_number(value):
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _format_number(value, value_format):
    """Format a chart number for static legends; mirrors the chart script formatter."""

    number = float(value)
    if value_format == "currency":
        digits = 2 if abs(number) < 10 else 0
        text = f"${abs(number):,.{digits}f}"
        return f"-{text}" if number < 0 else text
    if value_format == "percent":
        return f"{number:,.1f}".rstrip("0").rstrip(".") + "%"
    return f"{number:,.2f}".rstrip("0").rstrip(".")


# ---------------------------------------------------------------- metrics


def _sparkline(values, tone):
    """Return a static inline SVG trend line; coordinates are rounded for determinism."""

    numbers = [float(value) for value in values]
    low, high = min(numbers), max(numbers)
    span = (high - low) or 1.0
    width, height, pad = 120.0, 30.0, 2.0
    step = width / (len(numbers) - 1)
    points = [
        (index * step, pad + (height - 2 * pad) * (1 - (value - low) / span))
        for index, value in enumerate(numbers)
    ]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
    area = f"M0,{height:.0f} L" + " L".join(f"{x:.1f},{y:.1f}" for x, y in points) + f" L{width:.0f},{height:.0f} Z"
    return (
        f'<svg class="spark {tone}" viewBox="0 0 120 30" preserveAspectRatio="none" role="img" '
        f'aria-label="Trend across {len(numbers)} points">'
        f'<path class="spark-area" d="{area}"></path>'
        f'<polyline class="spark-line" points="{line}"></polyline></svg>'
    )


def _metric_items(model):
    items = []
    for index, metric in enumerate(_list(model.get("metrics"), "metrics")):
        if not isinstance(metric, dict):
            raise ValueError(f"metrics[{index}] must be an object")
        label = _required_text(metric, "label")
        value = _required_text(metric, "value")
        detail = str(metric.get("detail") or "")
        tone = str(metric.get("tone") or "neutral").lower()
        if tone not in _TONES:
            raise ValueError(f"metrics[{index}].tone is invalid")
        delta = str(metric.get("delta") or "")
        delta_tone = str(metric.get("deltaTone") or "neutral").lower()
        if delta_tone not in _TONES:
            raise ValueError(f"metrics[{index}].deltaTone is invalid")
        spark = _list(metric.get("spark"), f"metrics[{index}].spark")
        if spark and (len(spark) < 2 or not all(_is_number(value) for value in spark)):
            raise ValueError(f"metrics[{index}].spark must hold at least two finite numbers")
        items.append(
            {
                "label": label,
                "value": value,
                "detail": detail,
                "tone": tone,
                "delta": delta,
                "deltaTone": delta_tone,
                "spark": spark,
            }
        )
    return items


def _metrics(items):
    if not items:
        return '<p class="empty kpi-empty">No headline metrics were produced.</p>'
    count = len(items)
    # Balance wide bands into even rows (8 -> 4+4, 7 -> 4+3) instead of 6+2,
    # capped at the six column classes the stylesheet defines.
    columns = count if count <= 5 else min(6, -(-count // 2))
    # The last card absorbs a short final row so no empty grid cell shows.
    filler = (columns - count % columns) % columns
    rendered = []
    for position, item in enumerate(items):
        tone = item["tone"]
        flag = (
            f'<span class="tone-label">{_TONE_LABELS[tone]}</span>' if tone in _TONE_LABELS else ""
        )
        delta = (
            f'<div class="metric-delta {item["deltaTone"]}">{_escape(item["delta"])}</div>'
            if item["delta"]
            else ""
        )
        spark = _sparkline(item["spark"], tone) if item["spark"] else ""
        span = f" span-{filler + 1}" if filler and position == count - 1 else ""
        rendered.append(
            f'<article class="metric {tone}{span}"><div class="metric-label">'
            f'<span>{_escape(item["label"])}</span>{flag}</div>'
            f'<div class="metric-value">{_escape(item["value"])}</div>{delta}'
            f'<div class="metric-detail">{_escape(item["detail"])}</div>{spark}</article>'
        )
    return (
        f'<section class="kpis kpis-{columns}" aria-label="Headline metrics">'
        + "".join(rendered)
        + "</section>"
    )


# ---------------------------------------------------------------- tables


def _is_numeric(text):
    return bool(_NUMERIC_CELL.match(text.strip()))


def _cell_number(text):
    match = _CELL_NUMBER.search(str(text))
    if not match or not _is_numeric(str(text)):
        return None
    sign = -1.0 if "-" in match.group(0) else 1.0
    return sign * float(match.group(1).replace(",", ""))


def _cell(value):
    """Render one table cell with presentation-only treatment; text content is never recomputed."""
    text = str(value)
    stripped = text.strip()
    if _is_numeric(stripped):
        return f'<td class="num">{_escape(text)}</td>'
    tone = _BADGE_TONE.get(stripped.replace("_", " ").casefold())
    if tone:
        return f'<td><span class="badge {tone}">{_escape(stripped.replace("_", " "))}</span></td>'
    arm = _ARM_ID.match(stripped)
    if arm:
        return (
            f'<td class="rid" title="{_escape(stripped)}"><details><summary>'
            f'<span class="rid-name">{_escape(arm.group("name"))}</span>'
            f'<span class="rid-meta">{_escape(arm.group("rg"))} · {_escape(arm.group("type"))}</span>'
            f"</summary><code>{_escape(stripped)}</code></details></td>"
        )
    if _SNAKE.match(stripped):
        return f'<td title="{_escape(stripped)}">{_escape(stripped.replace("_", " "))}</td>'
    if any(len(token) > 32 for token in text.split()):
        return f'<td class="long">{_escape(text)}</td>'
    return f"<td>{_escape(text)}</td>"


def _bar_cell(value, peak):
    """A numeric cell with a proportional in-cell bar; the visible text is unchanged."""
    number = _cell_number(value)
    if number is None or peak <= 0:
        return _cell(value)
    width = min(100.0, abs(number) / peak * 100)
    return (
        f'<td class="num has-bar"><div class="bar-wrap"><span class="cell-track" aria-hidden="true">'
        f'<span class="cell-bar" style="width:{width:.1f}%"></span></span>'
        f"<span class=\"cell-value\">{_escape(value)}</span></div></td>"
    )


def _table(columns, rows, numeric_columns, bar_index=None, peak=0.0, totals=None):
    head = "".join(
        ('<th scope="col" class="num">' if numeric_columns[i] else '<th scope="col">')
        + f"{_escape(column)}</th>"
        for i, column in enumerate(columns)
    )
    body = "".join(
        "<tr>"
        + "".join(
            _bar_cell(cell, peak) if index == bar_index else _cell(cell)
            for index, cell in enumerate(row)
        )
        + "</tr>"
        for row in rows
    )
    foot = ""
    if totals:
        foot = (
            '<tfoot><tr class="totals">'
            + "".join(
                (
                    f'<th scope="row">{_escape(cell)}</th>'
                    if index == 0
                    else (
                        f'<td class="num">{_escape(cell)}</td>'
                        if _is_numeric(str(cell))
                        else f"<td>{_escape(cell)}</td>"
                    )
                )
                for index, cell in enumerate(totals)
            )
            + "</tr></tfoot>"
        )
    return (
        f'<div class="table-wrap"><table><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody>{foot}</table></div>"
    )


def _width(item, field, default):
    width = item.get("layout", item.get("width"))
    if width is None:
        return default
    if width not in _WIDTHS:
        raise ValueError(f"{field}.layout must be full or half")
    return width


def _place(cards):
    """Pair consecutive half-width cards; an unpaired half card spans the full row."""
    placed = []
    index = 0
    while index < len(cards):
        kind, inner, width = cards[index]
        if width == "half" and index + 1 < len(cards) and cards[index + 1][2] == "half":
            for pair in cards[index:index + 2]:
                placed.append(f'<section class="card {pair[0]}half">{pair[1]}</section>')
            index += 2
            continue
        placed.append(f'<section class="card {kind}full">{inner}</section>')
        index += 1
    return "".join(placed)


def _section_cards(model):
    cards = []
    for index, section in enumerate(_list(model.get("sections"), "sections")):
        if not isinstance(section, dict):
            raise ValueError(f"sections[{index}] must be an object")
        title = _required_text(section, "title")
        description = str(section.get("description") or "")
        columns = [str(item) for item in _list(section.get("columns"), "columns")]
        rows = _list(section.get("rows"), "rows")
        empty_message = str(section.get("emptyMessage") or "No rows.")
        width = _width(section, f"sections[{index}]", "full")
        if rows and not columns:
            raise ValueError(f"sections[{index}].columns is required when rows exist")
        for row_index, row in enumerate(rows):
            if not isinstance(row, list) or len(row) != len(columns):
                raise ValueError(
                    f"sections[{index}].rows[{row_index}] must match columns"
                )
        totals = _list(section.get("totals"), f"sections[{index}].totals")
        if totals and len(totals) != len(columns):
            raise ValueError(f"sections[{index}].totals must match columns")
        bar_column = section.get("barColumn")
        bar_index = None
        if bar_column is not None:
            if str(bar_column) not in columns:
                raise ValueError(f"sections[{index}].barColumn must name a column")
            bar_index = columns.index(str(bar_column))

        if rows:
            numeric_columns = [
                all(_is_numeric(str(row[i])) for row in rows if str(row[i]).strip() not in {"", "—"})
                and any(str(row[i]).strip() not in {"", "—"} for row in rows)
                for i in range(len(columns))
            ]
            peak = 0.0
            if bar_index is not None:
                peak = max(
                    (abs(n) for n in (_cell_number(row[bar_index]) for row in rows) if n is not None),
                    default=0.0,
                )
            if len(rows) > _COLLAPSE_AFTER:
                hidden = len(rows) - _VISIBLE_ROWS
                content = (
                    _table(columns, rows[:_VISIBLE_ROWS], numeric_columns, bar_index, peak, totals)
                    + f'<details class="more-rows"><summary>Show {hidden} more rows</summary>'
                    + _table(columns, rows[_VISIBLE_ROWS:], numeric_columns, bar_index, peak)
                    + "</details>"
                )
            else:
                content = _table(columns, rows, numeric_columns, bar_index, peak, totals)
            count = f'<span class="count">{len(rows)} {"row" if len(rows) == 1 else "rows"}</span>'
        else:
            content = f'<p class="empty">{_escape(empty_message)}</p>'
            count = ""
        description_html = (
            f'<p class="section-description">{_escape(description)}</p>' if description else ""
        )
        cards.append(
            (
                "",
                f'<div class="card-head"><h2>{_escape(title)}</h2>{count}</div>'
                f'{description_html}<div class="card-body">{content}</div>',
                width,
            )
        )
    return cards


# ---------------------------------------------------------------- charts


def _value_format(chart, label):
    explicit = chart.get("valueFormat")
    if explicit is not None:
        if explicit not in _VALUE_FORMATS:
            raise ValueError("chart.valueFormat must be currency, percent, or number")
        return explicit
    lowered = label.casefold()
    if "percent" in lowered or "%" in label:
        return "percent"
    if "usd" in lowered or "$" in label:
        return "currency"
    return "number"


def _chart_spec(chart, number, field, default_width):
    """Validate one chart; return (card class, card inner markup, width, script data or None)."""

    if not isinstance(chart, dict):
        raise ValueError(f"{field} must be an object")
    chart_type = str(chart.get("type") or "bar")
    if chart_type not in {"bar", "line", "doughnut"}:
        raise ValueError("chart.type must be bar, line, or doughnut")
    label = _required_text(chart, "label")
    labels = _list(chart.get("labels"), "chart.labels")
    series = _list(chart.get("series"), "chart.series")
    values = _list(chart.get("values"), "chart.values")
    if not series and len(labels) != len(values):
        raise ValueError("chart labels and values must have equal length")
    clean_series = []
    for index, item in enumerate(series):
        if not isinstance(item, dict):
            raise ValueError(f"chart.series[{index}] must be an object")
        series_values = _list(item.get("values"), f"chart.series[{index}].values")
        if len(series_values) != len(labels):
            raise ValueError("chart series values and labels must have equal length")
        series_tone = item.get("tone")
        if series_tone is not None and series_tone not in _TONES:
            raise ValueError("chart.series tone must be null or a valid tone")
        clean_series.append(
            {"label": _required_text(item, "label"), "values": series_values, "tone": series_tone}
        )
    if clean_series and chart_type == "doughnut":
        raise ValueError("chart.series is not supported for doughnut charts")
    tones = _list(chart.get("tones"), "chart.tones")
    if tones and len(tones) != len(values):
        raise ValueError("chart tones and values must have equal length")
    if any(tone is not None and tone not in _TONES for tone in tones):
        raise ValueError("chart.tones entries must be null or a valid tone")
    reference = chart.get("referenceValue")
    if reference is not None and not _is_number(reference):
        raise ValueError("chart.referenceValue must be a number")
    orientation = chart.get("orientation")
    if orientation is not None and orientation not in {"vertical", "horizontal"}:
        raise ValueError("chart.orientation must be vertical or horizontal")
    show_values = chart.get("showValues")
    if show_values is not None and not isinstance(show_values, bool):
        raise ValueError("chart.showValues must be true or false")
    width = _width(chart, field, default_width)
    heading = _escape(str(chart.get("title") or label))
    description = str(chart.get("description") or "")
    description_html = (
        f'<p class="section-description">{_escape(description)}</p>' if description else ""
    )
    head = f'<div class="card-head"><h2>{heading}</h2></div>{description_html}'
    if not labels:
        return (
            "chart-card ",
            f'{head}<p class="empty">No data points for this period.</p>',
            width,
            None,
        )
    str_labels = [str(item) for item in labels]
    if orientation is None:
        orientation = (
            "horizontal"
            if chart_type == "bar" and (len(str_labels) > 8 or max(len(x) for x in str_labels) > 14)
            else "vertical"
        )
    value_format = _value_format(chart, label)
    horizontal = orientation == "horizontal"
    if show_values is None:
        show_values = chart_type == "bar" and not clean_series and horizontal and len(str_labels) <= 15
    canvas_id = "finops-chart" if number == 0 else f"finops-chart-{number + 1}"
    data = {
        "id": canvas_id,
        "type": chart_type,
        "label": label,
        "labels": str_labels,
        "values": values,
        "series": clean_series or None,
        "stacked": bool(chart.get("stacked")),
        "tones": tones or None,
        "format": value_format,
        "horizontal": horizontal,
        "showValues": show_values,
        "reference": reference,
        "referenceLabel": str(chart.get("referenceLabel") or ""),
        "centerLabel": str(chart.get("centerLabel") or ""),
        "centerValue": str(chart.get("centerValue") or ""),
    }
    canvas = (
        f'<div class="chart-wrap"><canvas id="{canvas_id}" role="img" aria-label="{heading}">'
        f"</canvas></div>"
    )
    if chart_type == "doughnut":
        numbers = [float(value) for value in values if _is_number(value)]
        total = sum(numbers) if len(numbers) == len(values) and all(n >= 0 for n in numbers) else 0
        legend = []
        for index, (name, value) in enumerate(zip(str_labels, values)):
            share = (
                f'<span class="legend-share">{float(value) / total * 100:.1f}%</span>'
                if total > 0
                else ""
            )
            shown = _format_number(value, value_format) if _is_number(value) else str(value)
            tone = tones[index] if tones else None
            swatch = CHART_PALETTE[tone] if tone else SERIES[index % len(SERIES)]
            legend.append(
                f'<li><span class="swatch" style="background:{swatch}" aria-hidden="true"></span>'
                f'<span class="legend-label">{_escape(name)}</span>'
                f'<span class="legend-value">{_escape(shown)}</span>{share}</li>'
            )
        body = f'<div class="donut">{canvas}<ul class="legend">{"".join(legend)}</ul></div>'
    else:
        body = canvas
    return ("chart-card ", f'{head}<div class="card-body">{body}</div>', width, data)


_CHART_SCRIPT = """
<script nonce="{REPORT_NONCE}">
(function () {
  const report = __PAYLOAD__;
  if (!window.Chart) return;
  const p = report.palette;
  const series = report.series;
  Chart.defaults.font.family = '"Segoe UI", -apple-system, BlinkMacSystemFont, Roboto, sans-serif';
  Chart.defaults.color = p.text;
  const formatter = (format) => (v) => {
    const n = Number(v);
    if (format === 'currency') {
      const s = '$' + Math.abs(n).toLocaleString('en-US', {maximumFractionDigits: Math.abs(n) < 10 ? 2 : 0});
      return n < 0 ? '-' + s : s;
    }
    if (format === 'percent') { return n.toLocaleString('en-US', {maximumFractionDigits: 1}) + '%'; }
    return n.toLocaleString('en-US', {maximumFractionDigits: 2});
  };
  const toneColor = (t, fallback) => (t && p[t]) ? p[t] : fallback;
  const alpha = (hex, a) => {
    const n = parseInt(hex.slice(1), 16);
    return 'rgba(' + ((n >> 16) & 255) + ',' + ((n >> 8) & 255) + ',' + (n & 255) + ',' + a + ')';
  };
  report.charts.forEach((cd) => {
    const canvas = document.getElementById(cd.id);
    if (!canvas) return;
    const fmt = formatter(cd.format);
    const isLine = cd.type === 'line';
    const isDoughnut = cd.type === 'doughnut';
    const valueAxis = cd.horizontal ? 'x' : 'y';
    const categoryAxis = cd.horizontal ? 'y' : 'x';
    let datasets;
    if (isDoughnut) {
      datasets = [{label: cd.label, data: cd.values, borderColor: '#ffffff', borderWidth: 2, hoverOffset: 4,
        backgroundColor: cd.values.map((_, i) => toneColor(cd.tones && cd.tones[i], series[i % series.length]))}];
    } else if (cd.series) {
      datasets = cd.series.map((s, i) => {
        const c = toneColor(s.tone, series[i % series.length]);
        return {label: s.label, data: s.values, borderColor: c,
          backgroundColor: isLine ? alpha(c, cd.stacked ? 0.28 : 0.08) : c,
          fill: isLine && cd.stacked, borderWidth: isLine ? 2 : 0, borderRadius: isLine ? 0 : 3,
          pointRadius: s.values.length > 45 ? 0 : 2, maxBarThickness: 36, tension: 0.25};
      });
    } else {
      const colors = cd.tones ? cd.tones.map((t) => toneColor(t, p.brand)) : cd.values.map(() => p.brand);
      datasets = [{label: cd.label, data: cd.values,
        borderColor: isLine ? p.brand : colors, backgroundColor: isLine ? alpha(p.brand, 0.12) : colors,
        pointBackgroundColor: p.brand, pointRadius: cd.values.length > 45 ? 0 : 3,
        fill: isLine, borderWidth: isLine ? 2 : 0, borderRadius: isLine ? 0 : 4, maxBarThickness: 36, tension: 0.25}];
    }
    const scales = {};
    if (!isDoughnut) {
      const axisCommon = {grid: {color: p.grid}, ticks: {color: p.text}, border: {display: false}, stacked: cd.stacked};
      scales.x = Object.assign({}, axisCommon);
      scales.y = Object.assign({}, axisCommon);
      scales[valueAxis] = Object.assign({}, axisCommon, {beginAtZero: true, ticks: {color: p.text, callback: (v) => fmt(v)}});
      scales[categoryAxis].grid = {display: false};
      // Truncate long category labels on narrow screens; the tooltip keeps the full label.
      scales[categoryAxis].ticks = {color: p.text, autoSkip: !cd.horizontal, maxRotation: isLine ? 0 : 50, callback: function (value) {
        const label = String(this.getLabelForValue(value));
        const limit = canvas.parentElement.clientWidth < 560 ? 20 : 32;
        if (label.length <= limit) return label;
        const tail = Math.floor((limit - 1) / 2);
        return label.slice(0, limit - 1 - tail) + '\\u2026' + label.slice(label.length - tail);
      }};
      if (cd.reference !== null) {
        const peak = Math.max.apply(null, cd.values.map(Number).concat([cd.reference]));
        scales[valueAxis].suggestedMax = peak * 1.08;
      }
    }
    const referenceLine = {
      id: 'finopsReference',
      afterDatasetsDraw(chart) {
        if (cd.reference === null) return;
        const scale = chart.scales[valueAxis];
        const area = chart.chartArea;
        const at = scale.getPixelForValue(cd.reference);
        const ctx = chart.ctx;
        ctx.save();
        ctx.strokeStyle = p.critical;
        ctx.lineWidth = 2;
        ctx.setLineDash([6, 4]);
        ctx.beginPath();
        if (cd.horizontal) { ctx.moveTo(at, area.top); ctx.lineTo(at, area.bottom); }
        else { ctx.moveTo(area.left, at); ctx.lineTo(area.right, at); }
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.fillStyle = p.critical;
        ctx.font = '600 12px "Segoe UI", sans-serif';
        const text = cd.referenceLabel || fmt(cd.reference);
        if (cd.horizontal) {
          const fitsRight = at + 6 + ctx.measureText(text).width <= area.right;
          ctx.textAlign = fitsRight ? 'left' : 'right';
          ctx.fillText(text, fitsRight ? at + 6 : at - 6, area.top - 6);
        }
        else { ctx.textAlign = 'right'; ctx.fillText(text, area.right, at - 6); }
        ctx.restore();
      }
    };
    const valueLabels = {
      id: 'finopsValues',
      afterDatasetsDraw(chart) {
        if (!cd.showValues || isDoughnut) return;
        const ctx = chart.ctx;
        ctx.save();
        ctx.fillStyle = p.ink;
        ctx.font = '600 11px "Segoe UI", sans-serif';
        chart.getDatasetMeta(0).data.forEach((bar, i) => {
          const v = Number(cd.values[i]);
          const text = fmt(v);
          if (cd.horizontal) {
            ctx.textBaseline = 'middle';
            ctx.textAlign = v < 0 ? 'right' : 'left';
            ctx.fillText(text, bar.x + (v < 0 ? -6 : 6), bar.y);
          } else {
            ctx.textBaseline = 'bottom';
            ctx.textAlign = 'center';
            ctx.fillText(text, bar.x, bar.y - 4);
          }
        });
        ctx.restore();
      }
    };
    const centerText = {
      id: 'finopsCenter',
      afterDatasetsDraw(chart) {
        if (!isDoughnut || !cd.centerValue) return;
        const meta = chart.getDatasetMeta(0).data[0];
        if (!meta) return;
        const ctx = chart.ctx;
        ctx.save();
        ctx.textAlign = 'center';
        ctx.fillStyle = p.ink;
        ctx.font = '600 20px "Segoe UI", sans-serif';
        ctx.textBaseline = cd.centerLabel ? 'bottom' : 'middle';
        ctx.fillText(cd.centerValue, meta.x, meta.y + (cd.centerLabel ? 4 : 0));
        if (cd.centerLabel) {
          ctx.fillStyle = p.text;
          ctx.font = '12px "Segoe UI", sans-serif';
          ctx.textBaseline = 'top';
          ctx.fillText(cd.centerLabel, meta.x, meta.y + 8);
        }
        ctx.restore();
      }
    };
    if (cd.horizontal) {
      canvas.parentElement.style.height = Math.max(200, cd.labels.length * 30 + 50) + 'px';
    }
    const padding = {top: (cd.reference !== null && cd.horizontal) || (cd.showValues && !cd.horizontal) ? 18 : 0,
      right: cd.showValues && cd.horizontal ? 64 : 0};
    new Chart(canvas, {
      type: cd.type,
      data: {labels: cd.labels, datasets: datasets},
      options: {
        responsive: true,
        maintainAspectRatio: false,
        layout: {padding: padding},
        animation: false,
        cutout: isDoughnut ? '68%' : undefined,
        indexAxis: cd.horizontal ? 'y' : 'x',
        scales: isDoughnut ? {} : scales,
        plugins: {
          legend: {display: Boolean(cd.series), position: 'top', align: 'end', labels: {boxWidth: 10, boxHeight: 10}},
          tooltip: {callbacks: {label: (c) => ' ' + (cd.series ? c.dataset.label + ': ' : '') +
            fmt(isDoughnut ? c.parsed : (cd.horizontal ? c.parsed.x : c.parsed.y))}}
        }
      },
      plugins: [referenceLine, valueLabels, centerText]
    });
  });
})();
</script>"""


def _charts(model):
    """Return (chart cards, script). `chart` stays the primary chart; `charts` adds more."""

    specs = []
    primary = model.get("chart")
    if primary is not None:
        specs.append(_chart_spec(primary, 0, "chart", "full"))
    for index, chart in enumerate(_list(model.get("charts"), "charts")):
        specs.append(_chart_spec(chart, len(specs), f"charts[{index}]", "half"))
    data = [spec[3] for spec in specs if spec[3] is not None]
    cards = [spec[:3] for spec in specs]
    if not data:
        return cards, ""
    payload = json.dumps(
        {
            "palette": CHART_PALETTE,
            "series": SERIES,
            "charts": data,
        },
        ensure_ascii=True,
        separators=(",", ":"),
    ).replace("</", "<\\/")
    return cards, _CHART_SCRIPT.replace("__PAYLOAD__", payload)


# ---------------------------------------------------------------- page


def _display_time(value):
    """Format an ISO timestamp as 'YYYY-MM-DD HH:MM UTC'; other text is returned unchanged."""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return value
    if parsed.tzinfo is None:
        return parsed.strftime("%Y-%m-%d %H:%M")
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _scope_label(scopes):
    if not scopes:
        return "Scope not supplied"
    first = scopes[0]
    match = re.match(r"^/subscriptions/([^/\s]+)(?:/resourceGroups/([^/\s]+))?", first, re.IGNORECASE)
    if match:
        first = f"RG {match.group(2)}" if match.group(2) else f"Subscription {match.group(1)}"
    extra = f" +{len(scopes) - 1} more" if len(scopes) > 1 else ""
    return first + extra


def _status_chips(partial, metric_items, note_count):
    chips = []
    if partial:
        chips.append('<span class="chip warning">Partial data</span>')
    else:
        chips.append('<span class="chip good">Complete data</span>')
    critical = sum(1 for item in metric_items if item["tone"] == "critical")
    watch = sum(1 for item in metric_items if item["tone"] == "warning")
    if critical:
        chips.append(f'<span class="chip critical">{critical} need{"s" if critical == 1 else ""} action</span>')
    if watch:
        chips.append(f'<span class="chip warning">{watch} to watch</span>')
    if note_count:
        chips.append(f'<span class="chip neutral">{note_count} data {"note" if note_count == 1 else "notes"}</span>')
    return "".join(chips)


_STYLE = Template("""
:root { color-scheme: light; font-family: "Segoe UI Variable Text","Segoe UI","Segoe UI Web (West European)",-apple-system,BlinkMacSystemFont,Roboto,"Helvetica Neue",sans-serif; color:${text}; background:${canvas}; font-size:14.5px; line-height:1.45; }
* { box-sizing:border-box; }
body { margin:0; }
main { max-width:1280px; margin:0 auto; padding:20px 24px 28px; }
h1,h2,p { margin-top:0; }
.topbar { background:${ink}; color:#fff; font-size:.84rem; }
.topbar-inner { max-width:1280px; margin:0 auto; padding:9px 24px; display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
.brand-mark { width:14px; height:14px; border-radius:3px; background:linear-gradient(135deg,#50e6ff 0%,${brand} 100%); flex:none; }
.product { font-weight:600; }
.topbar .divider { width:1px; height:14px; background:rgba(255,255,255,.35); }
.topbar .refreshed { margin-left:auto; color:#fff; }
.masthead { display:flex; justify-content:space-between; align-items:flex-end; gap:16px 28px; flex-wrap:wrap; padding:6px 0 16px; border-bottom:1px solid ${border}; margin-bottom:16px; }
.masthead h1 { font-size:1.75rem; font-weight:600; letter-spacing:-.01em; color:${ink}; margin-bottom:4px; }
.masthead .subtitle { color:${muted}; max-width:760px; margin-bottom:0; }
.masthead-side { display:flex; flex-direction:column; align-items:flex-end; gap:8px; }
.scope { color:${muted}; font-size:.84rem; }
.scope strong { color:${text}; font-weight:600; }
.chips { display:flex; flex-wrap:wrap; justify-content:flex-end; gap:6px; }
.chip { display:inline-block; padding:2px 10px; border-radius:999px; font-size:.78rem; font-weight:600; border:1px solid; background:#fff; }
.chip.good { color:${good}; border-color:#9fd89f; background:${good_bg}; }
.chip.warning { color:${warning}; border-color:#f4bfab; background:${warning_bg}; }
.chip.critical { color:${critical}; border-color:#eeacb2; background:${critical_bg}; }
.chip.neutral { color:${muted}; border-color:${border}; }
.banner { border-radius:6px; padding:11px 16px; margin-bottom:16px; border:1px solid #f4bfab; border-left:4px solid ${warning}; background:${warning_bg}; color:${text}; }
.banner strong { color:${warning}; }
.kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(200px,1fr)); gap:1px; background:${border}; border:1px solid ${border}; border-radius:8px; overflow:hidden; margin-bottom:16px; }
.metric { background:#fff; padding:14px 18px 12px; box-shadow:inset 0 3px 0 transparent; display:flex; flex-direction:column; min-width:0; }
.metric.good { box-shadow:inset 0 3px 0 ${good}; }
.metric.warning { box-shadow:inset 0 3px 0 ${warning}; }
.metric.critical { box-shadow:inset 0 3px 0 ${critical}; }
.metric-label { color:${muted}; font-size:.82rem; font-weight:600; display:flex; justify-content:space-between; align-items:baseline; gap:8px; }
.metric-value { font-size:2rem; font-weight:600; line-height:1.15; letter-spacing:-.02em; margin:6px 0 2px; color:${ink}; font-variant-numeric:tabular-nums; overflow-wrap:anywhere; }
.metric-delta { font-size:.82rem; font-weight:600; font-variant-numeric:tabular-nums; }
.metric-delta.good { color:${good}; } .metric-delta.warning { color:${warning}; } .metric-delta.critical { color:${critical}; } .metric-delta.neutral { color:${muted}; }
.metric-detail { color:${muted}; font-size:.8rem; }
.tone-label { font-size:.72rem; font-weight:700; padding:0 6px; border-radius:4px; }
.metric.good .tone-label { color:${good}; background:${good_bg}; } .metric.warning .tone-label { color:${warning}; background:${warning_bg}; } .metric.critical .tone-label { color:${critical}; background:${critical_bg}; }
.spark { display:block; width:100%; height:30px; margin-top:auto; padding-top:8px; overflow:visible; }
.spark-line { fill:none; stroke:${brand}; stroke-width:1.6; vector-effect:non-scaling-stroke; stroke-linejoin:round; }
.spark-area { fill:${info_bg}; stroke:none; }
.spark.critical .spark-line { stroke:${critical}; } .spark.critical .spark-area { fill:${critical_bg}; }
.spark.warning .spark-line { stroke:${warning}; } .spark.warning .spark-area { fill:${warning_bg}; }
.spark.good .spark-line { stroke:${good}; } .spark.good .spark-area { fill:${good_bg}; }
.kpi-empty { margin-bottom:16px; }
.notes { background:${info_bg}; border:1px solid #b4d6fa; border-radius:6px; padding:10px 16px; margin-bottom:16px; }
.notes summary { cursor:pointer; font-weight:600; color:${brand_dark}; }
.notes .hint { font-weight:400; color:${muted}; font-size:.86rem; }
.notes ul { margin:10px 0 2px; padding-left:20px; font-size:.88rem; columns:2 380px; column-gap:32px; } .notes li { margin-bottom:6px; break-inside:avoid; }
.grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:16px; margin-bottom:16px; }
.grid > .full { grid-column:1 / -1; }
.card { background:#fff; border:1px solid ${border}; border-radius:8px; min-width:0; display:flex; flex-direction:column; }
.card-head { display:flex; align-items:baseline; justify-content:space-between; gap:12px; padding:12px 18px 0; }
h2 { font-size:1.02rem; font-weight:600; margin-bottom:2px; color:${ink}; }
.count { color:${muted}; font-size:.78rem; white-space:nowrap; font-variant-numeric:tabular-nums; }
.section-description { color:${muted}; font-size:.86rem; margin:0; padding:0 18px; }
.card-body { padding:12px 18px 16px; flex:1; }
.card > .empty { padding:12px 18px 16px; }
.table-wrap { overflow-x:auto; margin:0 -18px -16px; border-top:1px solid ${rule}; }
table { width:100%; border-collapse:collapse; font-size:.86rem; }
th,td { padding:7px 12px; text-align:left; border-bottom:1px solid ${rule}; vertical-align:top; }
th:first-child,td:first-child { padding-left:18px; } th:last-child,td:last-child { padding-right:18px; }
thead th { position:sticky; top:0; background:#f8f9fb; color:${muted}; font-size:.78rem; font-weight:600; border-bottom:1px solid ${border}; white-space:nowrap; }
tbody tr:hover { background:${info_bg}; }
tbody tr:last-child td { border-bottom:none; }
tfoot th,tfoot td { border-top:2px solid ${border}; border-bottom:none; font-weight:700; color:${ink}; background:#f8f9fb; }
th.num,td.num { text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums; }
td.has-bar { min-width:150px; }
.bar-wrap { display:flex; align-items:center; justify-content:flex-end; gap:10px; }
.cell-track { flex:0 0 64px; height:8px; border-radius:4px; background:${rule}; box-shadow:inset 0 0 0 1px ${border}; overflow:hidden; display:flex; justify-content:flex-start; }
.cell-bar { display:block; height:100%; min-width:2px; background:${brand}; border-radius:4px; }
.cell-value { min-width:0; }
.badge { display:inline-block; padding:1px 8px; border-radius:999px; font-size:.75rem; font-weight:600; white-space:nowrap; border:1px solid; }
.badge.good { color:${good}; background:${good_bg}; border-color:#9fd89f; }
.badge.warning { color:${warning}; background:${warning_bg}; border-color:#f4bfab; }
.badge.critical { color:${critical}; background:${critical_bg}; border-color:#eeacb2; }
.badge.neutral { color:${muted}; background:${neutral_bg}; border-color:${border}; }
td.rid details summary { cursor:pointer; list-style:none; }
td.rid summary::-webkit-details-marker { display:none; }
.rid-name { display:block; font-weight:600; color:${brand_dark}; }
.rid-meta { display:block; color:${muted}; font-size:.76rem; }
td.rid code { display:block; margin-top:4px; font-size:.74rem; color:${muted}; overflow-wrap:anywhere; }
.more-rows { border-top:1px solid ${rule}; margin:16px -18px -16px; } .more-rows > summary { cursor:pointer; color:${brand}; font-weight:600; font-size:.86rem; padding:9px 18px; }
.more-rows .table-wrap { margin:0; }
.chart-wrap { height:300px; position:relative; }
.grid > .half .chart-wrap { height:260px; }
.donut { display:grid; grid-template-columns:minmax(180px,240px) minmax(0,1fr); gap:20px; align-items:center; }
.donut .chart-wrap { height:220px; }
.legend { list-style:none; margin:0; padding:0; font-size:.85rem; }
.legend li { display:grid; grid-template-columns:12px minmax(0,1fr) auto 52px; gap:8px; align-items:center; padding:5px 0; border-bottom:1px solid ${rule}; }
.legend li:last-child { border-bottom:none; }
.swatch { width:12px; height:12px; border-radius:3px; }
.legend-label { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.legend-value { font-weight:600; font-variant-numeric:tabular-nums; text-align:right; }
.legend-share { color:${muted}; font-variant-numeric:tabular-nums; text-align:right; }
.empty { color:${muted}; font-style:italic; margin-bottom:0; }
code,td.long { overflow-wrap:anywhere; }
code { font-family:Consolas,"Cascadia Mono",monospace; }
.provenance { color:${muted}; font-size:.82rem; border-top:1px solid ${border}; padding-top:14px; margin-top:8px; display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:6px 28px; }
.provenance h2 { font-size:.9rem; color:${text}; grid-column:1 / -1; }
.provenance ul { margin:0; padding-left:18px; }
.provenance p { margin:0; }
@media (min-width:861px) { .kpis-1 { grid-template-columns:repeat(1,minmax(0,1fr)); } }
@media (min-width:861px) { .kpis-2 { grid-template-columns:repeat(2,minmax(0,1fr)); } }
@media (min-width:861px) { .kpis-3 { grid-template-columns:repeat(3,minmax(0,1fr)); } }
@media (min-width:861px) { .kpis-4 { grid-template-columns:repeat(4,minmax(0,1fr)); } }
@media (min-width:861px) { .kpis-5 { grid-template-columns:repeat(5,minmax(0,1fr)); } }
@media (min-width:861px) { .kpis-6 { grid-template-columns:repeat(6,minmax(0,1fr)); } }
@media (min-width:861px) { .metric.span-2 { grid-column:span 2; } .metric.span-3 { grid-column:span 3; } .metric.span-4 { grid-column:span 4; } .metric.span-5 { grid-column:span 5; } .metric.span-6 { grid-column:span 6; } }
.grid > .full .donut { grid-template-columns:minmax(180px,240px) minmax(0,480px); justify-content:center; gap:48px; }
@media (max-width:860px) {
  .grid { grid-template-columns:minmax(0,1fr); } .grid > .half { grid-column:1 / -1; }
  .kpis { grid-template-columns:repeat(2,minmax(0,1fr)); } .kpis > .metric:last-child:nth-child(odd) { grid-column:1 / -1; }
  .masthead-side { align-items:flex-start; } .chips { justify-content:flex-start; }
  .provenance { grid-template-columns:minmax(0,1fr); }
}
@media (max-width:640px) {
  main { padding:12px 10px 20px; } .topbar-inner { padding:8px 10px; } .masthead h1 { font-size:1.4rem; }
  .metric { padding:10px 12px; } .metric-value { font-size:1.35rem; }
  .card-head { padding:10px 12px 0; } .section-description { padding:0 12px; } .card-body { padding:10px 12px 12px; }
  .table-wrap { margin:0 -12px -12px; } .more-rows { margin:12px -12px -12px; }
  th,td { padding:7px 8px; } th:first-child,td:first-child { padding-left:12px; }
  table { min-width:640px; } td.long,td.rid { min-width:180px; }
  .chart-wrap { height:240px; }
  .donut,.grid > .full .donut { grid-template-columns:minmax(0,1fr); gap:20px; }
}
@media print {
  :root,body { background:#fff; }
  .topbar,.metric,.badge,.chip,.cell-bar,.spark { -webkit-print-color-adjust:exact; print-color-adjust:exact; }
  .card,.metric { break-inside:avoid; }
  details::details-content { content-visibility:visible; display:block; }
  .more-rows > summary,td.rid summary::after { display:none; }
  thead th { position:static; }
}
""").substitute(PALETTE)


def render_report(model):
    """Return deterministic self-contained report HTML for one structured model."""

    if not isinstance(model, dict):
        raise ValueError("model must be an object")
    title = _required_text(model, "title")
    description = str(model.get("description") or "")
    refreshed_at = _required_text(model, "refreshedAt")
    scopes = [str(item) for item in _list(model.get("scopeSummary"), "scopeSummary")]
    warnings = [str(item) for item in _list(model.get("warnings"), "warnings")]
    partial = bool(model.get("partial"))
    metric_items = _metric_items(model)

    warning_items = list(warnings)
    if partial and not warning_items:
        warning_items.append("Partial data: one or more source pulls were incomplete.")

    banner_html = ""
    if partial:
        banner_html = (
            '<aside class="banner partial" role="status"><strong>Partial data.</strong> '
            "One or more source pulls were incomplete, so totals may be understated. "
            "Review the data notes before acting on these figures.</aside>"
        )
    notes_html = ""
    if warning_items:
        notes_html = (
            '<aside class="notes"><details><summary>Data quality and methodology notes '
            f'({len(warning_items)}) <span class="hint">— read before acting on figures</span></summary><ul>'
            + "".join(f"<li>{_escape(item)}</li>" for item in warning_items)
            + "</ul></details></aside>"
        )

    scope_html = (
        "<ul>" + "".join(f"<li><code>{_escape(scope)}</code></li>" for scope in scopes) + "</ul>"
        if scopes
        else '<p class="empty">No managed scope summary was supplied.</p>'
    )
    chart_cards, chart_script = _charts(model)
    charts_html = f'<div class="grid charts">{_place(chart_cards)}</div>' if chart_cards else ""
    section_cards = _section_cards(model)
    sections_html = f'<div class="grid sections">{_place(section_cards)}</div>' if section_cards else ""
    refreshed_display = _escape(_display_time(refreshed_at))
    chips = _status_chips(partial, metric_items, len(warning_items))

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{_CSP}">
<title>{_escape(title)}</title>
<style nonce="{{REPORT_NONCE}}">{_STYLE}</style>
{_CHART_JS if chart_script else ""}
</head>
<body>
<div class="topbar"><div class="topbar-inner"><span class="brand-mark" aria-hidden="true"></span><span class="product">Azure FinOps</span><span class="divider" aria-hidden="true"></span><span>Live Report</span><span class="refreshed">Last refreshed: {refreshed_display}</span></div></div>
<main>
<header class="masthead"><div class="masthead-main"><h1>{_escape(title)}</h1><p class="subtitle">{_escape(description)}</p></div><div class="masthead-side"><div class="chips">{chips}</div><div class="scope">Scope: <strong>{_escape(_scope_label(scopes))}</strong></div></div></header>
{banner_html}
{_metrics(metric_items)}
{notes_html}
{charts_html}
{sections_html}
<footer class="provenance"><h2>Managed scope and provenance</h2>{scope_html}<p>Static snapshot generated deterministically by the FinOps SRE Agent pack. Figures refresh only when the scheduled task runs again; last refreshed {refreshed_display}.</p></footer>
</main>
{chart_script}
</body>
</html>
"""


def write_report(model, output_path):
    """Render a report and write it to output_path, returning the path."""

    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_report(model), encoding="utf-8")
    return str(path)
