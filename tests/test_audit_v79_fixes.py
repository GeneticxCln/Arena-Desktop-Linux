"""Regression tests for the v7.9 full-project bug audit fixes."""

from __future__ import annotations

import math
import os
import pathlib
import signal
import time
from unittest import mock

import pytest

from arena import agent, code_graph, config, models, terminal, themes
from arena.providers.deepseek import DeepSeekProvider
from arena.providers.freebuff import FreebuffProvider
from arena.providers.tencent import TencentProvider
from arena.web import app as web_app

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_c1_pty_signal_pgrp_never_kills_own_process_group():
    sess = object.__new__(terminal.PtySession)
    fake_proc = mock.MagicMock()
    fake_proc.poll.return_value = None
    fake_proc.pid = os.getpid()
    sess.proc = fake_proc

    with mock.patch("os.getpgid", return_value=os.getpgrp()), \
         mock.patch("os.killpg") as mock_killpg:
        sess._signal_pgrp(signal.SIGTERM)
        mock_killpg.assert_not_called()
        fake_proc.send_signal.assert_called_once_with(signal.SIGTERM)

        sess._signal_pgrp(signal.SIGKILL)
        mock_killpg.assert_not_called()
        fake_proc.kill.assert_called_once()


def test_c4_pyinstaller_spec_includes_arena_themes():
    spec_text = (REPO_ROOT / "arena-cli.spec").read_text(encoding="utf-8")
    assert "'arena.themes'" in spec_text


def test_c6_c7_tencent_userinfo_and_envelope_parser():
    prov = TencentProvider()

    # C7: Empty / error / non-dict HTTP 200 must NOT blindly return True
    with mock.patch.object(prov, "fetch_json", return_value={"ok": True, "status": 200, "data": {"code": 0, "data": None}}):
        assert prov._probe_userinfo_signed_in() is False
    with mock.patch.object(prov, "fetch_json", return_value={"ok": True, "status": 200, "data": {"ret": 1001, "msg": "not logged in"}}):
        assert prov._probe_userinfo_signed_in() is False
    with mock.patch.object(prov, "fetch_json", return_value={"ok": True, "status": 200, "data": None}):
        assert prov._probe_userinfo_signed_in() is None
    with mock.patch.object(prov, "fetch_json", return_value={"ok": True, "status": 200, "data": {"code": 0, "data": {"uid": "u123"}}}):
        assert prov._probe_userinfo_signed_in() is True

    # C6: Status metadata JSON envelope must NOT emit "success" as assistant reply
    st = {"buf": ""}
    evs = prov._parse_observed_sse_chunk('{"code": 0, "msg": "success", "data": null}\n', st)
    assert evs == []
    evs_done = prov._parse_observed_sse_chunk("data: [DONE]\n\n", st)
    assert evs_done == [{"type": "done"}]


def test_c6_freebuff_skips_user_echo_and_emits_done():
    prov = FreebuffProvider()
    st = {"buf": ""}
    assert prov._parse_observed_sse_chunk('{"role": "user", "text": "hello"}\n', st) == []
    assert prov._parse_observed_sse_chunk('{"code": 0, "text": "ok"}\n', st) == []
    assert prov._parse_observed_sse_chunk("data: [DONE]\n\n", st) == [{"type": "done"}]


def test_h1_code_graph_preserves_incoming_edges_after_body_edit(tmp_path):
    (tmp_path / "b.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    (tmp_path / "a.py").write_text("from b import helper\n\ndef main():\n    return helper()\n", encoding="utf-8")

    g = code_graph.CodeGraph(tmp_path)
    g.sync(force=True)
    callers_before = g.query_neighbors("helper", relation="callers")
    assert "main" in callers_before

    # Edit b.py body ONLY (same symbol name & binding signature!)
    time.sleep(0.02)
    (tmp_path / "b.py").write_text("def helper():\n    return 42\n", encoding="utf-8")
    g.sync(force=True)

    callers_after = g.query_neighbors("helper", relation="callers")
    assert "main" in callers_after


def test_m7_code_graph_recovers_from_corrupt_db(tmp_path):
    (tmp_path / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    g = code_graph.CodeGraph(tmp_path)
    g.db_path.parent.mkdir(parents=True, exist_ok=True)
    g.db_path.write_bytes(b"not a valid sqlite database file!!!")

    stats = g.sync(force=True)
    assert stats["parsed"] >= 1
    assert "alpha" in g.query_search("alpha")


def test_h2_dual_model_symlink_escape_blocked(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")
    opt_a = ws / "option-a"
    opt_a.mkdir()
    (opt_a / "escape.txt").symlink_to(outside)

    tools = agent.LocalTools(ws, out=opt_a)
    resolved, inside = tools.resolve("escape.txt", write=False)
    assert resolved == outside.resolve()
    assert inside is False

    resolved_w, inside_w = tools.resolve("escape.txt", write=True)
    assert resolved_w == outside.resolve()
    assert inside_w is False


def test_h3_h4_config_themes_and_api_hardening(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(web_app, "COOKIE_FILE", tmp_path / "cookies.txt")
    monkeypatch.setattr(web_app, "GLOBAL_MEMORY_FILE", tmp_path / "memory.md")
    monkeypatch.setattr(web_app, "_BOOT_NONCE", "")

    # Non-dict config.json returns {} safely
    (tmp_path / "config.json").write_text("null", encoding="utf-8")
    assert config.load_config() == {}
    (tmp_path / "config.json").write_text("[1, 2, 3]", encoding="utf-8")
    assert config.load_config() == {}
    assert isinstance(config.get_settings(), dict)

    # NaN / Inf font sizes normalize cleanly
    assert themes.normalize_font_size(math.nan) == "default"
    assert themes.normalize_font_size(math.inf) == "default"
    assert themes.normalize_font_size(-math.inf) == "default"

    client = web_app.app.test_client()
    headers = {"X-Arena-Token": web_app._API_TOKEN}

    # H4: Non-object JSON POST returns 400 (not HTTP 500)
    res_arr = client.post("/api/settings", json=[1, 2, 3], headers=headers)
    assert res_arr.status_code == 400
    res_str = client.post("/api/settings", json="hello", headers=headers)
    assert res_str.status_code == 400

    # H3: Settings import rejects symlinked global memory file
    target = tmp_path / "outside.txt"
    target.write_text("keep-me", encoding="utf-8")
    (tmp_path / "memory.md").symlink_to(target)
    res_imp = client.post(
        "/api/settings/import",
        json={"app": "Arena Desktop", "config": {"theme": "light"}, "memory_global": "pwned"},
        headers=headers,
    )
    assert res_imp.status_code == 400
    assert target.read_text(encoding="utf-8") == "keep-me"


def test_m6_models_rank_none_and_flat_catalog():
    sample = [
        {"id": "m1", "name": "Alpha", "arena": "text", "user_selectable": True, "rank": None},
        {"id": "m2", "name": "Beta", "arena": "text", "user_selectable": True},
        {"id": "m3", "name": "Gamma", "arena": "text", "user_selectable": True, "rank": 1},
    ]
    ranked = models.get_popular_models(sample)
    assert [m["id"] for m in ranked] == ["m3", "m1", "m2"]


def test_l4_deepseek_fragment_indices_when_id_starts_at_2():
    prov = DeepSeekProvider()
    st = {"buf": ""}
    chunk = (
        'data: {"p": "response/fragments", "o": "SET", "v": ['
        '{"id": 2, "type": "THINK", "content": "plan"}, '
        '{"id": 3, "type": "RESPONSE", "content": "answer"}'
        ']}\n\n'
    )
    evs = prov._parse_observed_sse_chunk(chunk, st)
    assert {"type": "reasoning", "text": "plan"} in evs
    assert {"type": "text", "text": "answer"} in evs
    assert st["frag_types"] == {0: "THINK", 1: "RESPONSE"}
