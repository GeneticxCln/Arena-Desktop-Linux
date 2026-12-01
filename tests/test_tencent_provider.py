"""Tests for Tencent AI Studio (aistudio.tencent.ai) provider integration."""
from __future__ import annotations

import re
from pathlib import Path

from arena import models, providers
from arena.providers.tencent import TencentProvider

ROOT = Path(__file__).resolve().parent.parent


def test_tencent_registered_across_backend_ui_and_spec():
    prov = providers.get_provider("tencent")
    assert isinstance(prov, TencentProvider)
    assert "tencent" in providers.EXTRA_PROVIDER_IDS
    assert "tencent" in providers.ALL_TRACK_IDS
    assert prov.origin == "https://aistudio.tencent.ai/"
    assert prov.badge == "T"
    assert prov.badge_class == "is-tencent"
    assert "tencent" in models.ORG_COLOR_MAP

    spec = (ROOT / "arena-cli.spec").read_text(encoding="utf-8")
    assert "'arena.providers.tencent'" in spec

    html = (ROOT / "arena/web/static/index.html").read_text(encoding="utf-8")
    assert 'data-new-tab-track="tencent"' in html
    assert "is-tencent" in html

    css = (ROOT / "arena/web/static/style.css").read_text(encoding="utf-8")
    assert ".ws-mode-badge.is-tencent" in css
    assert 'body[data-track="tencent"] .modality-chip' in css

    js = (ROOT / "arena/web/static/app.js").read_text(encoding="utf-8")
    assert "tencent:" in js
    assert "'tencent'" in js
    assert not re.search(r"[\u0400-\u04ff]", js)
    assert not re.search(r"[\u0400-\u04ff]", html)
    assert not re.search(r"[\u0400-\u04ff]", css)


def test_tencent_verify_does_not_false_positive_on_guest_composer(monkeypatch):
    prov = TencentProvider()
    prov.window = object()
    monkeypatch.setattr(prov, "has_desktop_runtime", lambda: True)
    monkeypatch.setattr(
        prov,
        "probe_page",
        lambda: {"href": "https://aistudio.tencent.ai/", "title": "Hy AI Studio", "body_sample": "", "has_composer": True},
    )

    # Guest session: composer exists, but getuserinfo returns HTTP 401
    monkeypatch.setattr(
        prov,
        "fetch_json",
        lambda url, **kw: {"ok": False, "status": 401, "data": {"error": {"message": "web cookie user is empty"}}},
    )
    res_guest = prov.verify()
    assert res_guest["signed_in"] is False

    # Signed-in session: getuserinfo returns HTTP 200 with user payload
    monkeypatch.setattr(
        prov,
        "fetch_json",
        lambda url, **kw: {"ok": True, "status": 200, "data": {"code": 0, "data": {"uid": "u123"}}},
    )
    res_auth = prov.verify()
    assert res_auth["signed_in"] is True

    # Redirected to login URL
    monkeypatch.setattr(
        prov,
        "probe_page",
        lambda: {"href": "https://aistudio.tencent.ai/login?redirect_uri=%2F", "title": "Sign in to Hy", "body_sample": "", "has_composer": False},
    )
    assert prov.verify()["signed_in"] is False


def test_tencent_non_chat_urls_and_model_probe(monkeypatch):
    prov = TencentProvider()
    assert prov._is_non_chat_url("https://aistudio.tencent.ai/modelSquare/home/list") is True
    assert prov._is_non_chat_url("https://aistudio.tencent.ai/login") is True
    assert prov._is_non_chat_url("https://aistudio.tencent.ai/") is False

    # DOM dropdown scrape path
    calls = {"n": 0}

    def _fake_eval(script, timeout=6.0):
        calls["n"] += 1
        if "home4-model-ctrl-value-display" in script and "trigger.click" not in script:
            return {"label": "Hy4 flash"}
        if "trigger.click" in script:
            return {"ok": True}
        return {
            "items": [
                {"name": "Hy4 flash", "desc": "A cost-effective model that inherits Hy4's capabilities"},
                {"name": "Hy4", "desc": "Latest Flagship Model: Agentic and Multimodal Expertise"},
            ]
        }

    monkeypatch.setattr(prov, "eval_js", _fake_eval)
    monkeypatch.setattr("arena.providers.tencent.time.sleep", lambda *_: None)
    probed = prov._probe_live_models()
    assert probed is not None
    assert probed["live"] is True
    assert probed["active_model"] == "Hy4 flash"
    assert [m["id"] for m in probed["models"]] == ["Hy4 flash", "Hy4"]
    assert "Vision" in probed["models"][1]["capabilities"]
    assert "Fast" in probed["models"][0]["capabilities"]

    # Fallback to modelTabInfo API when DOM dropdown unavailable
    prov2 = TencentProvider()
    monkeypatch.setattr(prov2, "eval_js", lambda script, timeout=6.0: {"ok": False})
    monkeypatch.setattr(
        prov2,
        "fetch_json",
        lambda url, **kw: {
            "ok": True,
            "status": 200,
            "data": {
                "data": [
                    {"modelName": "hy4-flash-g", "displayName": "Hy4 flash", "thinkMode": True},
                    {"modelName": "hy4", "displayName": "Hy4", "thinkMode": True},
                ]
            },
        },
    )
    probed2 = prov2._probe_live_models()
    assert probed2 is not None
    assert [m["id"] for m in probed2["models"]] == ["hy4-flash-g", "hy4"]


def test_tencent_sse_parser_handles_openai_hunyuan_and_custom_envelopes():
    prov = TencentProvider()
    state: dict = {}

    # Format A: OpenAI-style lowercase
    ev1 = prov._parse_observed_sse_chunk(
        'data: {"choices":[{"delta":{"reasoning_content":"step 1","content":"Hello"}}]}\n',
        state,
    )
    assert ev1 == [{"type": "reasoning", "text": "step 1"}, {"type": "text", "text": "Hello"}]

    # Format A2: Hunyuan PascalCase
    ev2 = prov._parse_observed_sse_chunk(
        'data: {"Choices":[{"Delta":{"ReasoningContent":"think","Content":" world"}}]}\n',
        state,
    )
    assert ev2 == [{"type": "reasoning", "text": "think"}, {"type": "text", "text": " world"}]

    # Format B: Cumulative reply inside nested data
    state2: dict = {}
    ev3 = prov._parse_observed_sse_chunk('data: {"data":{"thought":"plan","reply":"Hi"}}\n', state2)
    ev4 = prov._parse_observed_sse_chunk('data: {"data":{"reply":"Hi there"}}\n', state2)
    assert ev3 == [{"type": "reasoning", "text": "plan"}, {"type": "text", "text": "Hi"}]
    assert ev4 == [{"type": "text", "text": " there"}]

    # Format C: Yuanbao / Hy typed SSE chunks + NDJSON without data: prefix
    state3: dict = {}
    ev5 = prov._parse_observed_sse_chunk(
        'data: {"type":"think","content":"checking"}\n{"type":"text","msg":"Done!"}\n',
        state3,
    )
    assert ev5 == [{"type": "reasoning", "text": "checking"}, {"type": "text", "text": "Done!"}]
    assert "*stream*" in prov.observed_fetch_patterns


def test_tencent_providers_api_endpoint():
    from arena.web import app as web

    client = web.app.test_client()
    resp = client.get("/api/providers")
    assert resp.status_code == 200
    plist = resp.get_json()["providers"]
    entry = next((p for p in plist if p["id"] == "tencent"), None)
    assert entry is not None
    assert entry["name"] == "Tencent AI Studio"
    assert entry["origin"] == "https://aistudio.tencent.ai/"

    mresp = client.get("/api/providers/tencent/models")
    assert mresp.status_code == 200
    mdata = mresp.get_json()
    assert mdata["provider"] == "tencent"
    assert len(mdata["models"]) >= 1
