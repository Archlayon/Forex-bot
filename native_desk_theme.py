"""Theme system for the native desk GUI.

Supports light and dark palettes with semantic color categories.
The active theme is controlled by a module-level variable that can
be toggled at runtime via :func:`toggle_theme` or set directly with
:func:`set_theme`.

Backward compatibility: ``COLORS`` always reflects the *current* theme's
flat dictionary, so existing code that reads ``COLORS["background"]``
continues to work without changes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from tkinter import ttk

ThemeName = Literal["dark", "light"]

# ---------------------------------------------------------------------------
# Palette definitions
# ---------------------------------------------------------------------------
# Each palette uses the same keys as the original COLORS dict, plus
# new semantic keys (title, footer, grid_line, crosshair, etc.) that
# replace the hardcoded hex values scattered throughout native_desk.py.

_DARK = {
    # Surfaces
    "background": "#0d1117",       # GitHub dark canvas
    "sidebar": "#161b22",          # GitHub dark sidebar
    "panel": "#161b22",            # Card / panel surface
    "panel_alt": "#21262d",        # Hover / alt surface
    "border": "#30363d",           # Subtle dividers
    # Text
    "text": "#e6edf3",             # Primary text
    "muted": "#7d8590",            # Secondary / muted text
    "title": "#f0f6fc",            # Large titles (was hardcoded #f2f6fa)
    "footer": "#010409",           # Footer bar (was #081820)
    "inactive_text": "#a6b5c3",    # Inactive nav labels
    # Semantic — profit / loss
    "green": "#3fb950",            # Profit / buy / pass
    "green_dim": "#0d2818",        # Active nav highlight bg
    "green_active": "#0f9f67",     # Active button bg (was hardcoded)
    "red": "#f85149",              # Loss / sell / blocked
    "yellow": "#d29922",           # Warning / entry marker
    "blue": "#58a6ff",             # Accent / info / active timeframe
    # Chart-specific
    "grid_line": "#21262d",        # Chart grid (was #192630)
    "axis_line": "#484f58",        # Chart axes (was #45535f)
    "zero_line": "#3b4046",        # Zero/entry line (was #3a3a3a)
    "crosshair": "#6e7681",        # Crosshair (was #7b8995)
    "chart_bg": "#0d1117",         # Chart background fill
    "chart_bar_up": "#0d2818",     # Bullish bar fill
    "chart_bar_down": "#3d1214",   # Bearish bar fill
    "cumulative_positive": "#0d2818",
    "cumulative_negative": "#3d1214",
    "selection_bg": "#1f6feb",     # Treeview selected row
    # Tray icon
    "tray_bg": "#0b1c16",
    # Misc
    "entry_field_bg": "#0d1117",   # Text entry background
    "insert_bg": "#ffffff",        # Cursor insert color
}

_LIGHT = {
    # Surfaces
    "background": "#ffffff",
    "sidebar": "#f6f8fa",          # GitHub light sidebar
    "panel": "#f6f8fa",            # Card / panel surface
    "panel_alt": "#eaeef2",        # Hover / alt surface
    "border": "#d0d7de",           # Subtle dividers
    # Text
    "text": "#1f2328",             # Primary text
    "muted": "#656d76",            # Secondary / muted text
    "title": "#1f2328",            # Large titles
    "footer": "#eaeef2",           # Footer bar
    "inactive_text": "#656d76",    # Inactive nav labels
    # Semantic — profit / loss
    "green": "#1a7f37",            # Profit / buy / pass
    "green_dim": "#dafbe1",        # Active nav highlight bg
    "green_active": "#1a7f37",     # Active button bg
    "red": "#cf222e",              # Loss / sell / blocked
    "yellow": "#9a6700",           # Warning / entry marker
    "blue": "#0969da",             # Accent / info / active timeframe
    # Chart-specific
    "grid_line": "#eaeef2",
    "axis_line": "#8c959f",
    "zero_line": "#afb8c1",
    "crosshair": "#57606a",
    "chart_bg": "#ffffff",
    "chart_bar_up": "#dafbe1",
    "chart_bar_down": "#ffebe9",
    "cumulative_positive": "#dafbe1",
    "cumulative_negative": "#ffebe9",
    "selection_bg": "#0969da",
    # Tray icon
    "tray_bg": "#dafbe1",
    # Misc
    "entry_field_bg": "#ffffff",
    "insert_bg": "#1f2328",
}

_PALETTES: dict[ThemeName, dict[str, str]] = {
    "dark": _DARK,
    "light": _LIGHT,
}

# ---------------------------------------------------------------------------
# Active theme state
# ---------------------------------------------------------------------------

_current_theme: ThemeName = "dark"

# COLORS is a live dict — it always reflects the active palette values.
# We copy rather than alias so that clear()/update() in set_theme()
# never mutates the source palettes.
COLORS: dict[str, str] = dict(_PALETTES[_current_theme])


def get_theme() -> ThemeName:
    """Return the currently active theme name."""
    return _current_theme


def set_theme(name: ThemeName) -> None:
    """Switch to a named theme and update ``COLORS`` in place.

    Existing references to the ``COLORS`` dict (e.g. ``from
    native_desk_theme import COLORS``) will immediately see the new
    values because we mutate the dict rather than rebinding the name.
    """
    global _current_theme
    if name not in _PALETTES:
        return
    _current_theme = name
    COLORS.clear()
    COLORS.update(_PALETTES[name])


def toggle_theme() -> ThemeName:
    """Toggle between light and dark. Returns the new theme name."""
    new: ThemeName = "light" if _current_theme == "dark" else "dark"
    set_theme(new)
    return new


def is_dark() -> bool:
    """True when the dark theme is active."""
    return _current_theme == "dark"


def is_light() -> bool:
    """True when the light theme is active."""
    return _current_theme == "light"


# ---------------------------------------------------------------------------
# Style application helper
# ---------------------------------------------------------------------------

def apply_ttk_styles(style: ttk.Style) -> None:
    """Apply all ttk widget styles using the current palette.

    Call this after :func:`set_theme` or :func:`toggle_theme` to refresh
    ttk widget appearances.  The caller is responsible for refreshing
    any plain ``tk`` widgets that use hardcoded ``bg=`` / ``fg=``
    kwargs — those must be updated individually.
    """
    # Frames
    style.configure("TFrame", background=COLORS["background"])
    style.configure("Card.TFrame", background=COLORS["panel"], relief="flat")

    # Labels
    style.configure(
        "TLabel", background=COLORS["background"], foreground=COLORS["text"]
    )
    style.configure("Muted.TLabel", foreground=COLORS["muted"])
    style.configure(
        "Status.TLabel",
        font=("Segoe UI", 10, "bold"),
        foreground=COLORS["green"],
    )
    style.configure(
        "Title.TLabel",
        font=("Segoe UI", 19, "bold"),
        foreground=COLORS["title"],
    )

    # Buttons
    style.configure("TButton", padding=(8, 5), background=COLORS["panel_alt"])
    style.map(
        "TButton",
        background=[
            ("active", COLORS["panel"]),
            ("disabled", COLORS["panel_alt"]),
        ],
        foreground=[("disabled", COLORS["muted"])],
    )

    # Accent button (green for confirm actions)
    style.configure(
        "Accent.TButton",
        padding=(12, 6),
        background=COLORS["green_active"],
        foreground=COLORS["background"],
    )
    style.map(
        "Accent.TButton",
        background=[
            ("active", COLORS["green"]),
            ("disabled", COLORS["panel_alt"]),
        ],
        foreground=[("disabled", COLORS["muted"])],
    )

    # Treeview
    style.configure(
        "Treeview",
        background=COLORS["panel"],
        fieldbackground=COLORS["panel"],
        foreground=COLORS["text"],
        bordercolor=COLORS["border"],
    )
    style.map(
        "Treeview",
        background=[("selected", COLORS["selection_bg"])],
    )

    # Notebook
    style.configure(
        "TNotebook", background=COLORS["background"], borderwidth=0
    )
    style.configure(
        "TNotebook.Tab",
        background=COLORS["panel_alt"],
        foreground=COLORS["muted"],
        padding=(12, 8),
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", COLORS["panel"])],
        foreground=[("selected", COLORS["text"])],
    )
