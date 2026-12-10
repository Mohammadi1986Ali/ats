"""Small, server-rendered SVG charts for the ATS dashboard."""

from collections import Counter
from datetime import UTC, datetime, timedelta
from html import escape
from math import cos, radians, sin
from textwrap import wrap
from urllib.parse import quote


def inline_chart(svg, chart_id):
    """Mount only internally generated SVG; Streamlit strips SVG from ordinary HTML."""
    encoded = quote(svg, safe="")
    return (
        f'<div id="{escape(chart_id)}" class="ats-svg-host"></div>'
        "<script>(() => {"
        f'const host = document.getElementById(decodeURIComponent("{quote(chart_id, safe="")}"));'
        f'const svg = decodeURIComponent("{encoded}");'
        'const node = new DOMParser().parseFromString(svg, "image/svg+xml").documentElement;'
        'if (host && node.localName === "svg") host.replaceChildren(node);'
        "})();</script>"
    )


def _ring_point(degrees):
    angle = radians(degrees - 90)
    return f"{60 + 44 * cos(angle):.3f} {60 + 44 * sin(angle):.3f}"


def donut_ring(
    counts, palette, *, center_value=None, center_caption="scored CVs",
    aria_label="CV classification breakdown",
):
    total = sum(counts.values())
    value = str(total if center_value is None else center_value)
    value_size = min(19, 140 / max(1, len(value)))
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
        tooltip = f"{name}: {share:.0%} ({count} of {total} {total_noun})"
        inner = f"<title>{tooltip}</title>"
        attrs = (
            f'class="ats-ring-slice" stroke="{color}" tabindex="0" '
            f'role="img" aria-label="{tooltip}" stroke-width="14" fill="none"'
        )
        if count == total:
            shape = f'<circle {attrs} cx="60" cy="60" r="44">{inner}</circle>'
        else:
            gap = min(1.7, angle / 4)
            first, last = _ring_point(start + gap), _ring_point(start + angle - gap)
            arc = f"M {first} A 44 44 0 {int(angle - 2 * gap > 180)} 1 {last}"
            shape = f'<path {attrs} d="{arc}">{inner}</path>'
        start += angle
        lines = wrap(label, width=15, break_long_words=False)
        y_start = 58 if len(lines) == 1 else 51
        title_lines = "".join(
            f'<text class="ats-ring-tip-name" x="60" y="{y_start + i * 10}">{escape(line)}</text>'
            for i, line in enumerate(lines)
        )
        slices.append(
            shape + '<g class="ats-ring-tip" aria-hidden="true">' + title_lines
            + f'<text class="ats-ring-tip-share" x="60" y="74">'
            f'{share:.0%} · {count} {count_noun}</text></g>'
        )
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" class="ats-ring-svg" viewBox="0 0 120 120" '
        f'aria-label="{escape(aria_label)}">'
        '<circle class="ats-ring-track" cx="60" cy="60" r="44" fill="none" stroke-width="14"/>'
        f'{"".join(slices)}'
        '<g class="ats-ring-default" aria-hidden="true">'
        f'<text class="ats-ring-count" x="60" y="59" font-size="{value_size:.1f}">'
        f'{escape(value)}</text><text class="ats-ring-caption" x="60" y="73">'
        f'{escape(center_caption)}</text></g></svg>'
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
