"""
Shared Appearance & Theme registry for Arena Desktop.

Single source of truth for allowed theme IDs, aliases, appearance defaults,
settings validation, zero-FOUC HTML attribute injection, native window boot
background colors, and Quick Ask popup styling.
"""

from __future__ import annotations

import math
from typing import Any, Dict

VALID_THEMES = (
    "system",
    "graphite",
    "paper",
    "midnight",
    "forest",
    "nord",
    "dusk",
    "latte",
)

THEME_ALIASES: Dict[str, str] = {
    "dark": "graphite",
    "light": "paper",
}

LIGHT_THEMES = frozenset({"paper", "latte"})

VALID_ACCENTS = (
    "default",
    "emerald",
    "blue",
    "violet",
    "amber",
    "rose",
    "teal",
)

VALID_FONT_SIZES = ("compact", "default", "comfortable", "large")
_NUMERIC_FONT_SIZE_MAP = {
    12: "compact",
    13: "compact",
    14: "default",
    15: "comfortable",
    16: "large",
    17: "large",
    18: "large",
}

VALID_FONT_FAMILIES = ("sans", "serif", "mono")
VALID_CHAT_WIDTHS = ("focused", "standard", "wide", "full")
VALID_DENSITIES = ("compact", "comfortable", "spacious")

APPEARANCE_DEFAULTS: Dict[str, Any] = {
    "theme": "graphite",
    "accent": "default",
    "font_size": "default",
    "font_family": "sans",
    "chat_width": "standard",
    "density": "comfortable",
    "bg_glow": True,
    "code_wrap": False,
    "reduce_motion": False,
    "theme_sync_terminal": True,
    "google_oled_black": True,
}

APPEARANCE_KEYS = frozenset(APPEARANCE_DEFAULTS.keys())

THEME_BOOT_PALETTES: Dict[str, Dict[str, str]] = {
    "graphite": {
        "scheme": "dark",
        "bg": "#262624",
        "surface": "#30302e",
        "border": "#454441",
        "text": "#f5f4f0",
        "muted": "#a7a49e",
        "accent": "#f2efe9",
        "accent_fg": "#262624",
    },
    "paper": {
        "scheme": "light",
        "bg": "#f7f6f2",
        "surface": "#ffffff",
        "border": "#dedbd3",
        "text": "#201f1c",
        "muted": "#6c6962",
        "accent": "#201f1c",
        "accent_fg": "#f7f6f2",
    },
    "midnight": {
        "scheme": "dark",
        "bg": "#0d1117",
        "surface": "#161b22",
        "border": "#2b323c",
        "text": "#e6edf3",
        "muted": "#8b949e",
        "accent": "#58a6ff",
        "accent_fg": "#0d1117",
    },
    "forest": {
        "scheme": "dark",
        "bg": "#19201c",
        "surface": "#222b26",
        "border": "#36443c",
        "text": "#ecf2ed",
        "muted": "#9aa89e",
        "accent": "#9fd3aa",
        "accent_fg": "#132018",
    },
    "nord": {
        "scheme": "dark",
        "bg": "#242933",
        "surface": "#2e3440",
        "border": "#434c5e",
        "text": "#eceff4",
        "muted": "#a5b1c2",
        "accent": "#88c0d0",
        "accent_fg": "#1d222b",
    },
    "dusk": {
        "scheme": "dark",
        "bg": "#1b1824",
        "surface": "#242030",
        "border": "#3a344c",
        "text": "#f0ebf8",
        "muted": "#a89ec0",
        "accent": "#ebbcba",
        "accent_fg": "#1b1824",
    },
    "latte": {
        "scheme": "light",
        "bg": "#f4f6f9",
        "surface": "#ffffff",
        "border": "#d6dde6",
        "text": "#1b2430",
        "muted": "#5d6b7c",
        "accent": "#2563eb",
        "accent_fg": "#ffffff",
    },
}

ACCENT_EXPORT_COLORS: Dict[str, tuple[str, str]] = {
    "default": ("#356b45", "#9fd3aa"),
    "emerald": ("#15803d", "#4ade80"),
    "blue": ("#2563eb", "#60a5fa"),
    "violet": ("#7c3aed", "#a78bfa"),
    "amber": ("#b45309", "#fbbf24"),
    "rose": ("#e11d48", "#fb7185"),
    "teal": ("#0f766e", "#2dd4bf"),
}


def normalize_theme(value: Any) -> str:
    raw = str(value or "").strip().lower()
    raw = THEME_ALIASES.get(raw, raw)
    return raw if raw in VALID_THEMES else APPEARANCE_DEFAULTS["theme"]


def normalize_accent(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return raw if raw in VALID_ACCENTS else APPEARANCE_DEFAULTS["accent"]


def normalize_font_size(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            return APPEARANCE_DEFAULTS["font_size"]
        return _NUMERIC_FONT_SIZE_MAP.get(int(round(value)), APPEARANCE_DEFAULTS["font_size"])
    raw = str(value or "").strip().lower()
    if raw.endswith("px") and raw[:-2].isdigit():
        return _NUMERIC_FONT_SIZE_MAP.get(int(raw[:-2]), APPEARANCE_DEFAULTS["font_size"])
    if raw.isdigit():
        return _NUMERIC_FONT_SIZE_MAP.get(int(raw), APPEARANCE_DEFAULTS["font_size"])
    return raw if raw in VALID_FONT_SIZES else APPEARANCE_DEFAULTS["font_size"]


def normalize_font_family(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return raw if raw in VALID_FONT_FAMILIES else APPEARANCE_DEFAULTS["font_family"]


def normalize_chat_width(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return raw if raw in VALID_CHAT_WIDTHS else APPEARANCE_DEFAULTS["chat_width"]


def normalize_density(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return raw if raw in VALID_DENSITIES else APPEARANCE_DEFAULTS["density"]


def normalize_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def normalize_appearance_patch(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of *patch* with any appearance keys normalized."""
    out = dict(patch)
    if "theme" in out:
        out["theme"] = normalize_theme(out["theme"])
    if "accent" in out:
        out["accent"] = normalize_accent(out["accent"])
    if "font_size" in out:
        out["font_size"] = normalize_font_size(out["font_size"])
    if "font_family" in out:
        out["font_family"] = normalize_font_family(out["font_family"])
    if "chat_width" in out:
        out["chat_width"] = normalize_chat_width(out["chat_width"])
    if "density" in out:
        out["density"] = normalize_density(out["density"])
    for key in ("bg_glow", "code_wrap", "reduce_motion", "theme_sync_terminal", "google_oled_black"):
        if key in out:
            out[key] = normalize_bool(out[key], bool(APPEARANCE_DEFAULTS[key]))
    return out


def resolve_appearance(cfg: Dict[str, Any] | None) -> Dict[str, Any]:
    """Merge saved config with appearance defaults, normalizing every field."""
    src = cfg if isinstance(cfg, dict) else {}
    merged = dict(APPEARANCE_DEFAULTS)
    for key in APPEARANCE_KEYS:
        if key in src:
            merged[key] = src[key]
    return normalize_appearance_patch(merged)


def boot_palette(cfg: Dict[str, Any] | None) -> Dict[str, str]:
    """Return the boot window palette for the saved theme (system defaults to graphite)."""
    app_cfg = resolve_appearance(cfg)
    theme = app_cfg["theme"]
    if theme == "system":
        theme = "graphite"
    return dict(THEME_BOOT_PALETTES.get(theme, THEME_BOOT_PALETTES["graphite"]))


def boot_background_color(cfg: Dict[str, Any] | None) -> str:
    return boot_palette(cfg)["bg"]


def html_boot_attrs(cfg: Dict[str, Any] | None) -> tuple[str, str]:
    """Return (html_data_attrs_string, color_scheme_meta_value) for zero-FOUC boot."""
    a = resolve_appearance(cfg)
    theme = a["theme"]
    scheme = "light dark" if theme == "system" else ("light" if theme in LIGHT_THEMES else "dark")
    resolved_boot = "graphite" if theme == "system" else theme
    attrs = (
        f'data-theme="{resolved_boot}" '
        f'data-theme-pref="{theme}" '
        f'data-accent="{a["accent"]}" '
        f'data-font-size="{a["font_size"]}" '
        f'data-font-family="{a["font_family"]}" '
        f'data-chat-width="{a["chat_width"]}" '
        f'data-density="{a["density"]}" '
        f'data-bg-glow="{"on" if a["bg_glow"] else "off"}" '
        f'data-code-wrap="{"on" if a["code_wrap"] else "off"}" '
        f'data-reduce-motion="{"true" if a["reduce_motion"] else "false"}" '
        f'data-terminal-sync="{"on" if a["theme_sync_terminal"] else "off"}" '
        f'data-google-oled="{"on" if a["google_oled_black"] else "off"}"'
    )
    return attrs, scheme


def export_accent_pair(cfg: Dict[str, Any] | None) -> tuple[str, str]:
    accent = resolve_appearance(cfg)["accent"]
    return ACCENT_EXPORT_COLORS.get(accent, ACCENT_EXPORT_COLORS["default"])


def quick_ask_html(cfg: Dict[str, Any] | None) -> str:
    """Build themed HTML for the desktop tray Quick Ask popup window."""
    p = boot_palette(cfg)
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\"><title>Quick ask</title>"
        "<style>"
        f"body{{margin:0;background:{p['bg']};color:{p['text']};font-family:system-ui,sans-serif}}"
        ".wrap{padding:14px}"
        "h1{font-size:13px;margin:0 0 8px;font-weight:650}"
        f"textarea{{width:100%;box-sizing:border-box;height:74px;resize:none;border-radius:8px;border:1px solid {p['border']};background:{p['surface']};color:{p['text']};padding:8px;font:inherit}}"
        ".row{display:flex;justify-content:flex-end;gap:8px;margin-top:10px}"
        f"button{{border-radius:7px;border:1px solid {p['accent']};background:{p['accent']};color:{p['accent_fg']};padding:6px 14px;font-weight:650;cursor:pointer}}"
        f"button.q{{background:{p['surface']};color:{p['muted']};border-color:{p['border']}}}"
        "</style></head><body><div class=\"wrap\">"
        "<h1>Quick ask \u2014 starts a new chat</h1>"
        "<textarea id=\"t\" placeholder=\"Ask something\u2026 (Enter to send, Shift+Enter for a new line)\"></textarea>"
        "<div class=\"row\"><button class=\"q\" id=\"cancel\">Cancel</button><button id=\"send\">Send</button></div>"
        "</div><script>"
        "const t=document.getElementById('t'); t.focus();"
        "const go=()=>{ const v=t.value.trim(); if(!v) return; window.pywebview.api.submit(v); };"
        "document.getElementById('send').onclick=go;"
        "document.getElementById('cancel').onclick=()=>window.pywebview.api.submit('');"
        "t.addEventListener('keydown',e=>{ if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();go();} if(e.key==='Escape') window.pywebview.api.submit(''); });"
        "</script></body></html>"
    )
