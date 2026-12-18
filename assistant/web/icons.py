"""Line icons from the vendored sprite (static/icons/ui.svg)."""

from __future__ import annotations

from markupsafe import Markup

from .assets import static_url

SPRITE = "icons/ui.svg"


def icon(name: str, cls: str = "", label: str = "") -> Markup:
    """An inline icon: decoration, unless it has a label."""
    if label:
        spoken = Markup('role="img" aria-label="{0}"><title>{0}</title>').format(label)
    else:
        spoken = Markup('aria-hidden="true">')
    return Markup('<svg class="{}" {}<use href="{}#{}"/></svg>').format(
        f"i {cls}".strip(), spoken, static_url(SPRITE), name
    )
