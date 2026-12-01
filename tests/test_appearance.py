"""Tests for Arena Desktop Appearance settings, multi-theme registry, and zero-FOUC boot."""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess

import pytest

from arena import config, themes
from arena.web import app as web_app

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC_DIR = REPO_ROOT / "arena" / "web" / "static"


class TestThemeRegistry:
    def test_aliases_and_defaults(self):
        assert themes.normalize_theme("dark") == "graphite"
        assert themes.normalize_theme("light") == "paper"
        assert themes.normalize_theme("PAPER") == "paper"
        assert themes.normalize_theme("system") == "system"
        assert themes.normalize_theme("nonexistent-theme") == "graphite"
        assert themes.normalize_theme(None) == "graphite"

    def test_numeric_and_named_font_sizes(self):
        assert themes.normalize_font_size(13) == "compact"
        assert themes.normalize_font_size("14px") == "default"
        assert themes.normalize_font_size("15") == "comfortable"
        assert themes.normalize_font_size(16) == "large"
        assert themes.normalize_font_size("comfortable") == "comfortable"
        assert themes.normalize_font_size("bogus") == "default"

    def test_normalize_patch_full(self):
        out = themes.normalize_appearance_patch({
            "theme": "light",
            "accent": "VIOLET",
            "font_size": "15px",
            "font_family": "serif",
            "chat_width": "wide",
            "density": "compact",
            "bg_glow": "false",
            "code_wrap": True,
            "reduce_motion": 1,
            "theme_sync_terminal": "off",
            "google_oled_black": False,
            "unrelated_key": 42,
        })
        assert out == {
            "theme": "paper",
            "accent": "violet",
            "font_size": "comfortable",
            "font_family": "serif",
            "chat_width": "wide",
            "density": "compact",
            "bg_glow": False,
            "code_wrap": True,
            "reduce_motion": True,
            "theme_sync_terminal": False,
            "google_oled_black": False,
            "unrelated_key": 42,
        }

    def test_boot_background_and_quick_ask_html(self):
        assert themes.boot_background_color({"theme": "paper"}) == "#f7f6f2"
        assert themes.boot_background_color({"theme": "latte"}) == "#f4f6f9"
        assert themes.boot_background_color({"theme": "midnight"}) == "#0d1117"
        assert themes.boot_background_color({"theme": "forest"}) == "#19201c"
        assert themes.boot_background_color({"theme": "nord"}) == "#242933"
        assert themes.boot_background_color({"theme": "dusk"}) == "#1b1824"
        assert themes.boot_background_color({"theme": "system"}) == "#262624"

        qa_light = themes.quick_ask_html({"theme": "paper"})
        assert "background:#f7f6f2" in qa_light
        assert "color:#201f1c" in qa_light

    def test_html_boot_attrs_color_scheme(self):
        attrs_light, scheme_light = themes.html_boot_attrs({"theme": "paper", "accent": "blue", "density": "compact"})
        assert scheme_light == "light"
        assert 'data-theme="paper"' in attrs_light
        assert 'data-accent="blue"' in attrs_light
        assert 'data-density="compact"' in attrs_light

        attrs_sys, scheme_sys = themes.html_boot_attrs({"theme": "system"})
        assert scheme_sys == "light dark"
        assert 'data-theme-pref="system"' in attrs_sys

    def test_export_accent_pairs(self):
        for acc in themes.VALID_ACCENTS:
            light_hex, dark_hex = themes.export_accent_pair({"accent": acc})
            assert light_hex.startswith("#") and dark_hex.startswith("#")


class TestAppearanceApiAndZeroFouc:
    @pytest.fixture()
    def client(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
        monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
        monkeypatch.setattr(web_app, "_BOOT_NONCE", "")
        return web_app.app.test_client()

    def test_settings_persistence_and_app_wide_visibility(self, client):
        headers = {"X-Arena-Token": web_app._API_TOKEN}
        res = client.post(
            "/api/settings",
            json={
                "theme": "light",
                "accent": "emerald",
                "font_size": "15px",
                "font_family": "serif",
                "chat_width": "wide",
                "density": "compact",
                "bg_glow": False,
                "code_wrap": True,
                "reduce_motion": True,
                "theme_sync_terminal": False,
                "google_oled_black": False,
            },
            headers=headers,
        )
        assert res.status_code == 200

        # Visible in both Arena and Google tracks (app-wide, not tracked per mode)
        for url in ("/api/settings", "/api/settings?track=google"):
            got = client.get(url, headers=headers).get_json()
            assert got["theme"] == "paper"
            assert got["accent"] == "emerald"
            assert got["font_size"] == "comfortable"
            assert got["font_family"] == "serif"
            assert got["chat_width"] == "wide"
            assert got["density"] == "compact"
            assert got["bg_glow"] is False
            assert got["code_wrap"] is True
            assert got["reduce_motion"] is True
            assert got["theme_sync_terminal"] is False
            assert got["google_oled_black"] is False

    def test_index_injects_saved_appearance_zero_fouc(self, client):
        headers = {"X-Arena-Token": web_app._API_TOKEN}
        client.post(
            "/api/settings",
            json={"theme": "latte", "accent": "rose", "font_family": "mono", "chat_width": "focused"},
            headers=headers,
        )
        resp = client.get("/")
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert 'data-theme="latte"' in body
        assert 'data-accent="rose"' in body
        assert 'data-font-family="mono"' in body
        assert 'data-chat-width="focused"' in body
        assert '<meta name="color-scheme" content="light">' in body

    def test_export_html_uses_saved_accent(self, client):
        headers = {"X-Arena-Token": web_app._API_TOKEN}
        client.post("/api/settings", json={"accent": "violet"}, headers=headers)
        html_out = web_app._chat_export_html({
            "chat_id": "c1",
            "title": "Sample",
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert "--accent:#7c3aed" in html_out
        assert "--accent:#a78bfa" in html_out


class TestStaticAppearanceIntegrity:
    def test_css_balanced_and_all_themes_defined(self):
        css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
        assert css.count("{") == css.count("}")
        for theme_id in ("graphite", "paper", "midnight", "forest", "nord", "dusk", "latte"):
            assert f'html[data-theme="{theme_id}"]' in css
        for accent_id in ("emerald", "blue", "violet", "amber", "rose", "teal"):
            assert f'html[data-accent="{accent_id}"]' in css
            assert f'html[data-theme="paper"][data-accent="{accent_id}"]' in css

    def test_no_cyrillic_in_static_assets(self):
        for name in ("style.css", "app.js", "index.html"):
            text = (STATIC_DIR / name).read_text(encoding="utf-8")
            assert not re.search(r"[\u0400-\u04FF]", text), f"Cyrillic found in {name}"

    def test_app_js_wires_appearance_and_passes_node_check(self):
        js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
        for needle in (
            "renderAppearancePanel",
            "applyAppearance",
            "saveAppearance",
            "syncTerminalAppearance",
            "id: 'appearance'",
        ):
            assert needle in js
        if shutil.which("node"):
            proc = subprocess.run(
                ["node", "--check", str(STATIC_DIR / "app.js")],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
