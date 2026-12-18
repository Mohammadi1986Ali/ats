"""Small, server-rendered SVG charts for the ATS dashboard."""

from collections import Counter
from datetime import UTC, datetime, timedelta
from html import escape
from math import cos, radians, sin
from urllib.parse import quote

_RING_TOOLTIP_SCRIPT = """
const tooltip = document.createElement('div');
tooltip.className = 'ats-ring-tooltip';
tooltip.hidden = true;
tooltip.setAttribute('role', 'tooltip');
const swatch = document.createElement('i');
const copy = document.createElement('span');
tooltip.append(swatch, copy);
host.classList.add('ats-ring-host');
host.append(tooltip);
function show(slice, x, y) {
    copy.textContent = slice.dataset.tip;
    swatch.style.backgroundColor = slice.getAttribute('stroke');
    tooltip.hidden = false;
    const rect = host.getBoundingClientRect();
    const left = Math.max(8, Math.min(x + 12, window.innerWidth - tooltip.offsetWidth - 8));
    const top = y + tooltip.offsetHeight + 20 < window.innerHeight
        ? y + 12 : Math.max(8, y - tooltip.offsetHeight - 12);
    tooltip.style.left = (left - rect.left) + 'px';
    tooltip.style.top = (top - rect.top) + 'px';
}
for (const slice of node.querySelectorAll('.ats-ring-slice')) {
    const follow = (event) => show(slice, event.clientX, event.clientY);
    slice.addEventListener('pointerenter', follow);
    slice.addEventListener('pointermove', follow);
    slice.addEventListener('pointerleave', () => { tooltip.hidden = true; });
    slice.addEventListener('focus', () => {
        const rect = slice.getBoundingClientRect();
        show(slice, rect.x + rect.width / 2, rect.y + rect.height / 2);
    });
    slice.addEventListener('blur', () => { tooltip.hidden = true; });
}
"""


def inline_chart(svg, chart_id, *, ring_tooltip=False):
    """Mount only internally generated SVG; Streamlit strips SVG from ordinary HTML."""
    encoded = quote(svg, safe="")
    return (
        f'<div id="{escape(chart_id)}" class="ats-svg-host"></div>'
        "<script>(() => {"
        f'const host = document.getElementById(decodeURIComponent("{quote(chart_id, safe="")}"));'
        f'const svg = decodeURIComponent("{encoded}");'
        'const node = new DOMParser().parseFromString(svg, "image/svg+xml").documentElement;'
        'if (!host || node.localName !== "svg") return; host.replaceChildren(node);'
        + (_RING_TOOLTIP_SCRIPT if ring_tooltip else "")
        + "})();</script>"
    )


def cv_status_chart(scored, processing, failed):
    counts = {"Scored": scored, "Processing": processing, "Failed": failed}
    palette = (("Scored", "#378add"), ("Processing", "#ef9f27"), ("Failed", "#c24444"))
    total = sum(counts.values())
    noun = "CV" if total == 1 else "CVs"
    ring = donut_ring(counts, palette, aria_label="CV status breakdown")
    chart = inline_chart(ring, "ats-dashboard-cv-ring", ring_tooltip=True)
    legend = "".join(
        f'<div><dt><i style="--ats-status-color:{color}" aria-hidden="true"></i>{label}</dt>'
        f'<dd>{counts[label]:,}</dd></div>'
        for label, color in palette
    )
    return (
        '<section class="ats-dashboard-cv-status" aria-label="CV status">'
        f'<div class="ats-dashboard-cv-ring">{chart}'
        '<div class="ats-dashboard-cv-total">'
        f'<strong>{total:,}</strong><span>{noun}</span></div></div>'
        f'<dl class="ats-dashboard-cv-legend" aria-label="CV status counts">{legend}</dl></section>'
    )


def _ring_point(degrees):
    angle = radians(degrees - 90)
    return f"{60 + 44 * cos(angle):.3f} {60 + 44 * sin(angle):.3f}"


def donut_ring(counts, palette, *, aria_label="CV classification breakdown"):
    total = sum(counts.values())
    start = 0.0
    slices = []
    for label, color in palette:
        count = counts[label]
        if not count:
            continue
        share = count / total
        angle = 360 * share
        name = escape(label)
        total_noun = "CV" if total == 1 else "CVs"
        count_noun = "CV" if count == 1 else "CVs"
        accessible = f"{name}: {share:.0%} ({count} of {total} {total_noun})"
        tooltip = f"{name}: {share:.0%} · {count} {count_noun}"
        attrs = (
            f'class="ats-ring-slice" stroke="{escape(color)}" tabindex="0" role="img" '
            f'aria-label="{accessible}" data-tip="{tooltip}" stroke-width="18" fill="none"'
        )
        if count == total:
            shape = f'<circle {attrs} cx="60" cy="60" r="44"/>'
        else:
            first, last = _ring_point(start), _ring_point(start + angle)
            arc = f"M {first} A 44 44 0 {int(angle > 180)} 1 {last}"
            shape = f'<path {attrs} d="{arc}"/>'
        start += angle
        slices.append(shape)
    hold = '<circle class="ats-ring-track" cx="60" cy="60" r="44" fill="none" stroke-width="18"/>'
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" class="ats-ring-svg" viewBox="0 0 120 120" '
        f'aria-label="{escape(aria_label)}">{hold if not total else ""}{"".join(slices)}</svg>'
    )


def scoring_days(dates, today=None):
    today = today if today is not None else datetime.now(UTC).astimezone().date()
    counts = Counter(
        (stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp).astimezone().date()
        for stamp in dates
    )
    days = [today - timedelta(days=offset) for offset in range(6, -1, -1)]
    return [(day.strftime("%b %d"), counts[day]) for day in days]


def scoring_trend(days):
    peak = max(count for _, count in days)
    ceiling = max(1, peak)
    bottom = 111
    xs = [41 + i * 65 for i in range(len(days))]
    ys = [bottom - (count / ceiling) * 90 for _, count in days]
    curve = f"M {xs[0]} {ys[0]:.2f}"
    for left, y0, right, y1 in zip(xs[:-1], ys[:-1], xs[1:], ys[1:], strict=True):
        mid = (left + right) / 2
        # Horizontal tangents through the observed points; no invented overshoot.
        curve += f" C {mid} {y0:.2f} {mid} {y1:.2f} {right} {y1:.2f}"
    grid = []
    for value in sorted({0, ceiling // 2, ceiling}):
        y = bottom - (value / ceiling) * 90
        grid.append(
            f'<line x1="30" x2="442" y1="{y:.2f}" y2="{y:.2f}"/>'
            f'<text x="24" y="{y + 3:.2f}" text-anchor="end">{value}</text>'
        )
    marks = []
    for (label, count), x, y in zip(days, xs, ys, strict=True):
        day = escape(label)
        marks.append(
            f'<circle class="ats-trend-dot" cx="{x}" cy="{y:.2f}" r="4" tabindex="0" '
            f'aria-label="{day}: {count} scored CVs"><title>{day}: {count} scored CVs</title>'
            f'</circle><text class="ats-trend-date" x="{x}" y="133">{day}</text>'
        )
    filled = f"{curve} L {xs[-1]} {bottom} H {xs[0]} Z"
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" class="ats-trend-svg" viewBox="0 0 454 142" '
        'aria-label="CVs scored by day">'
        f'<g class="ats-trend-grid" aria-hidden="true">{"".join(grid)}</g>'
        f'<path class="ats-trend-area" d="{filled}"/>'
        f'<path class="ats-trend-line" d="{curve}" fill="none"/>'
        f'{"".join(marks)}</svg>'
    )


def scoring_period_details(days):
    scored = sum(count for _, count in days)
    active = sum(count > 0 for _, count in days)
    busiest_day, peak = max(reversed(days), key=lambda day: day[1])
    items = [
        ("Scored in 7 days", str(scored)),
        ("Days with scoring", f"{active} of {len(days)}"),
        ("Busiest day", f"{busiest_day} · {peak}" if peak else "None yet"),
    ]
    blocks = "".join(
        f"<div><dt>{escape(label)}</dt><dd>{escape(value)}</dd></div>"
        for label, value in items
    )
    return f'<dl class="ats-trend-insights">{blocks}</dl>'
