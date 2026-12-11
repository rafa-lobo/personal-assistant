"""Server-side SVG for the habits screen (no chart library, no build step).

Colors come from CSS custom properties (see app.css), so light and dark themes
are each picked explicitly there.
"""

from __future__ import annotations

import datetime as dt
from html import escape

from markupsafe import Markup

from ..checkin.stats import DONE, FUTURE, MISSED, NO_DATA, HabitStats, ScaleSeries
from .formatting import short_date

STATE_LABELS = {DONE: "feito", MISSED: "não feito", NO_DATA: "sem registro"}
WEEKDAY_INITIALS = ["S", "T", "Q", "Q", "S", "S", "D"]


def habit_grid(stats: HabitStats, today: dt.date, kind: str | None = None) -> Markup:
    """Cells link to that day's check-in (of `kind`, when known)."""
    cell, gap, left, top = 22, 4, 16, 2
    cols = len(stats.grid[0]) if stats.grid else 0
    width = left + cols * (cell + gap)
    height = top + 7 * (cell + gap)
    out = [
        f'<svg class="grid" viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="Mapa das últimas {cols} semanas: {escape(stats.label)}">'
    ]
    for r, label in enumerate(WEEKDAY_INITIALS):
        y = top + r * (cell + gap) + cell / 2 + 4
        out.append(f'<text class="axis" x="0" y="{y}">{label}</text>')
    for r, row in enumerate(stats.grid):
        for c, item in enumerate(row):
            state = item["state"]
            if state == FUTURE:
                continue
            x, y = left + c * (cell + gap), top + r * (cell + gap)
            tip = f"{short_date(item['date'])}: {STATE_LABELS[state]}"
            today_cls = " today" if item["date"] == today else ""
            href = f"/checkin?d={item['date'].isoformat()}" + (
                f"&amp;t={escape(kind)}" if kind else ""
            )
            out.append(
                f'<a href="{href}" aria-label="{escape(tip)} (abrir check-in)">'
                f'<rect class="cell {state}{today_cls}" x="{x}" y="{y}" width="{cell}" '
                f'height="{cell}" rx="4" data-tip="{escape(tip)}">'
                f"<title>{escape(tip)}</title></rect></a>"
            )
    out.append("</svg>")
    return Markup("".join(out))


def scale_line(series: ScaleSeries) -> Markup:
    w, h = 320, 120
    left, right, top, bottom = 18, 6, 8, 18
    n = len(series.points)
    pw, ph = w - left - right, h - top - bottom

    def x(i: int) -> float:
        return left + (pw * i / (n - 1) if n > 1 else pw / 2)

    def y(v: int) -> float:
        return top + ph * (5 - v) / 4

    out = [
        f'<svg class="line" viewBox="0 0 {w} {h}" role="img" '
        f'aria-label="{escape(series.label)}: últimos {n} dias">'
    ]
    for v in range(1, 6):
        out.append(
            f'<line class="gridline" x1="{left}" x2="{w - right}" y1="{y(v)}" y2="{y(v)}"/>'
            f'<text class="axis" x="0" y="{y(v) + 4}">{v}</text>'
        )
    if n:
        out.append(
            f'<text class="axis" x="{left}" y="{h - 3}">{short_date(series.points[0][0])}</text>'
            f'<text class="axis end" x="{w - right}" y="{h - 3}">'
            f"{short_date(series.points[-1][0])}</text>"
        )
    # Line segments break where a day has no value.
    segments: list[list[str]] = [[]]
    for i, (_, v) in enumerate(series.points):
        if v is None:
            if segments[-1]:
                segments.append([])
            continue
        segments[-1].append(f"{x(i):.1f},{y(v):.1f}")
    for seg in segments:
        if len(seg) > 1:
            out.append(f'<polyline class="series" points="{" ".join(seg)}"/>')
        elif len(seg) == 1:
            px, py = seg[0].split(",")
            out.append(f'<circle class="dot" cx="{px}" cy="{py}" r="3"/>')
    # Crosshair + hover targets (one column per day, wider than the mark).
    out.append(
        f'<line class="crosshair" x1="0" x2="0" y1="{top}" y2="{h - bottom}" visibility="hidden"/>'
    )
    out.append('<circle class="hover-dot" r="4.5" visibility="hidden"/>')
    col = pw / (n - 1) if n > 1 else pw
    for i, (d, v) in enumerate(series.points):
        tip = f"{short_date(d)}: {v if v is not None else 'sem registro'}"
        cy = f' data-cy="{y(v):.1f}"' if v is not None else ""
        out.append(
            f'<rect class="hit" x="{x(i) - col / 2:.1f}" y="0" width="{col:.1f}" height="{h}" '
            f'data-cx="{x(i):.1f}"{cy} data-tip="{escape(tip)}"/>'
        )
    out.append("</svg>")
    return Markup("".join(out))
